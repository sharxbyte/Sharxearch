"""Sharxearch orchestrator (FastAPI). Listens on 127.0.0.1 only; exposed to the tailnet by
`tailscale serve` on the Windows host."""
from __future__ import annotations

import asyncio
import contextvars
import hashlib
import json
import os
import re
import time
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit

import httpx
from fastapi import FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from pydantic import BaseModel

from . import VERSION, algebra, answers, calc, media, net, shopping, verticals
from .assist import EXPANSION_KINDS, Assistant, VisionUnsupported
from .heuristics import (STOPWORDS, _tokens, content_terms, coverage, definition_intent, is_question, keyword_query,
                         similarity, spam_score)
from .sources import age_hours, age_label, classify, news_intent
from .store import Store, domain_of, normalize_url

DATA = Path(os.environ.get("SHARXEARCH_DATA", "/var/lib/sharxearch"))
SEARX_DIRECT = os.environ.get("SHARXEARCH_SEARX_DIRECT", "http://127.0.0.1:38520")
SEARX_VPN = os.environ.get("SHARXEARCH_SEARX_VPN", "http://127.0.0.1:38522")
VPN_CONFIGURED = net.vpn_up
VPN_CONF = Path("/etc/sharxearch/vpn.conf")     # exists = a VPN is set up (it may still be starting)
LMS_URL = os.environ.get("SHARXEARCH_LMS_URL", "http://127.0.0.1:1234")
ASSIST_MODEL = os.environ.get("SHARXEARCH_ASSIST_MODEL", "qwen/qwen3-vl-8b")
# "Broaden search": a small model that parses and rewrites search terms (pick one that doesn't refuse ordinary words)
EXPAND_MODEL = os.environ.get("SHARXEARCH_EXPAND_MODEL", "qwen/qwen3-4b-2507")
ASSIST_TTL = int(os.environ.get("SHARXEARCH_ASSIST_TTL", "300"))       # unload model after 5 min idle
PACED_TTL = float(os.environ.get("SHARXEARCH_PACED_TTL_MINUTES", "60")) * 60   # files/shopping/research site: queries
STALE_MAX = 8 * 86400        # a saved answer older than this is never used, even as a fallback
STATIC = Path(__file__).parent / "static"
TABS = ("all", "images", "videos", "news", "research", "files", "shopping")

store = Store(DATA / "index.sqlite3")
EXPAND_TTL = int(os.environ.get("SHARXEARCH_EXPAND_TTL", "1800"))     # small model: unload after 30 min idle
assistant = Assistant(LMS_URL, ASSIST_MODEL, ASSIST_TTL, store, expand_model=EXPAND_MODEL, expand_ttl=EXPAND_TTL,
                      answer_model=os.environ.get("SHARXEARCH_ANSWER_MODEL", ""))
http = httpx.AsyncClient(timeout=12, headers={"User-Agent": f"sharxearch/{VERSION}"})
app = FastAPI(title="Sharxearch", docs_url=None, redoc_url=None, openapi_url=None)
last_activity = time.time()
STARTED = time.time()
WARMUP = 120                 # seconds after boot during which "backends down" means "still starting"


def is_proxied(request: Request) -> bool:
    h = request.headers
    return "tailscale-user-login" in h or "x-forwarded-for" in h


# Who is asking. The Windows front door (wake agent, 127.0.0.1:38471) is the only way in from the
# tailnet; it identifies the node with `tailscale whois` and always sets these headers itself.
#   owner  - the owner's own devices (shared history "owner")
#   member - another user inside the tailnet (own history)
#   guest  - a node shared in from another tailnet (own history, VPN forced on)
CURRENT = contextvars.ContextVar("sharxearch_user", default=("owner", "owner"))
STALE = contextvars.ContextVar("sharxearch_stale", default=None)   # set by run_search: did any engine answer from the saved copy?


def identify(request: Request) -> tuple[str, str]:
    role = request.headers.get("x-sharxearch-role", "")
    if role in ("owner", "member", "guest"):
        user = request.headers.get("x-sharxearch-user", "")[:120] or "unknown"
        return ("owner" if role == "owner" else user), role
    if is_proxied(request):          # reached the tailnet without the front door: least privilege
        return (request.headers.get("tailscale-user-login") or "unknown")[:120], "guest"
    return "owner", "owner"         # direct local access on the host PC itself


def current_user() -> str:
    return CURRENT.get()[0]


def is_guest() -> bool:
    return CURRENT.get()[1] == "guest"


@app.middleware("http")
async def activity(request: Request, call_next):
    global last_activity
    if not request.url.path.startswith(("/healthz", "/internal")):
        last_activity = time.time()
    CURRENT.set(identify(request))
    resp = await call_next(request)
    resp.headers.setdefault("Referrer-Policy", "no-referrer")
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("Permissions-Policy", "interest-cohort=(), browsing-topics=()")
    return resp


@app.get("/healthz")
async def healthz():
    return {"ok": True, "version": VERSION}


DESKTOP_PORT = 3390          # xrdp (server/desktop/setup-desktop.sh), loopback only


def desktop_connected() -> bool:
    """Is someone connected to the VM's desktop? Then it isn't idle, whatever the search server sees."""
    want = f":{DESKTOP_PORT:04X}"
    for table in ("/proc/net/tcp", "/proc/net/tcp6"):
        try:
            with open(table) as f:
                next(f, None)
                for line in f:
                    parts = line.split()
                    if len(parts) > 3 and parts[1].endswith(want) and parts[3] == "01":   # ESTABLISHED
                        return True
        except OSError:
            pass
    return False


@app.get("/internal/idle")
async def idle(request: Request):
    if is_proxied(request):                      # only the host agent, never tailnet clients
        raise HTTPException(404)
    return {"idle_seconds": 0 if desktop_connected() else time.time() - last_activity}


# ------------------------------------------------------------------ metasearch

EXTRA_FIELDS = ("thumbnail", "thumbnail_src", "img_src", "resolution", "img_format", "length", "author",
                "authors", "journal", "doi", "pdf_url", "publisher", "isbn", "template", "iframe_src")


async def metasearch(q: str, vpn: bool, page: int, via: str = "main", categories: str | None = None,
                     time_range: str | None = None, engines: str | None = None,
                     reuse: float = 0) -> list[dict] | None:
    """Web results via SearXNG; None means the metasearch backend itself failed.
    `via` tags where a result came from (main query, community side-query, news/day, ...).

    Every search asks the engines again, so a repeated search can surface new results (they are
    marked and put first: see freshen()). The last answer to each identical request (same user,
    query, page, category, time range, engine and VPN setting) is saved and used only
      * when the engines don't answer (then the page says so), or
      * within `reuse` seconds, for the paced tabs whose many site: queries would otherwise get
        the engines to rate-limit us.
    Answers to other, different searches are never mixed in."""
    key = "web3:" + hashlib.sha256(json.dumps(
        [current_user(), int(vpn), page, q, categories, time_range, engines]).encode()).hexdigest()
    if reuse:
        if (hit := store.cache_get(key, max_age=reuse)) is not None:
            return [dict(r, via=via) for r in hit]
        if store.cache_get(key + ":empty", max_age=reuse) is not None:
            return []
    base = SEARX_VPN if vpn else SEARX_DIRECT
    params = {"q": q, "format": "json", "pageno": page}
    if categories:
        params["categories"] = categories
    if time_range:
        params["time_range"] = time_range
    if engines:
        params["engines"] = engines
    try:
        r = await http.get(f"{base}/search", params=params, timeout=20)
        r.raise_for_status()
        data = r.json()
    except (httpx.HTTPError, ValueError):
        if (old := store.cache_get(key, max_age=STALE_MAX)) is not None:
            if (flag := STALE.get()) is not None:
                flag.append(q)
            return [dict(r, via=via) for r in old]
        return None
    out = []
    for i, x in enumerate(data.get("results", [])):
        if not x.get("url", "").startswith(("http://", "https://")) or not domain_of(x["url"]):
            continue                              # some news engines emit hostless redirect paths
        r = {"url": x["url"], "title": x.get("title", ""), "snippet": x.get("content", "") or "",
             "domain": domain_of(x["url"]), "source": "web", "engines": x.get("engines", []),
             "src_rank": i, "src_score": float(x.get("score") or 0), "via": via,
             "published": x.get("publishedDate")}
        r.update({k: ("https:" + v if isinstance(v, str) and v.startswith("//") else v)   # protocol-relative URLs
                  for k in EXTRA_FIELDS if (v := x.get(k))})
        out.append(r)
    # Wikipedia (and similar) arrive as infoboxes rather than results
    for box in data.get("infoboxes", []):
        url = box.get("id") or ""
        if url.startswith(("http://", "https://")) and "wikipedia.org" in url:
            out.append({"url": url, "title": box.get("infobox", ""), "snippet": (box.get("content") or "")[:400],
                        "domain": domain_of(url), "source": "web", "engines": box.get("engines", []),
                        "src_rank": 0, "src_score": 1.0, "via": via, "published": None,
                        "thumbnail": box.get("img_src")})
    store.cache_put(key if out else key + ":empty", out)
    return out


def is_blacklisted(domain: str, bl: dict) -> bool:
    parts = domain.split(".")
    return any(".".join(parts[i:]) in bl for i in range(len(parts) - 1))


_TRACKING = re.compile(r"^(?:utm_\w+|srsltid|msockid|gclid|fbclid|msclkid|dclid|igshid|mc_[ce]id)$", re.I)


def untracked(url: str) -> str:
    """The address without click-tracking parameters, which make copies of one page look like different results."""
    base, _, query = url.partition("?")
    kept = [(k, v) for k, v in parse_qsl(query, keep_blank_values=True) if not _TRACKING.match(k)]
    return base + ("?" + urlencode(kept) if kept else "")


def merge(results: list[dict], key=lambda r: normalize_url(r["url"])) -> list[dict]:
    """Drop blacklisted domains and fold duplicates (same page from several queries/engines)."""
    bl = store.blacklist(current_user())
    seen: dict[str, dict] = {}
    for r in results:
        r["domain"] = r.get("domain") or domain_of(r["url"])
        if is_blacklisted(r["domain"], bl):
            continue
        k = key(r)
        if "?" in k:
            k = untracked(k)
        if k in seen:
            s = seen[k]
            s["dupes"] = s.get("dupes", 0) + 1
            s["published"] = s.get("published") or r.get("published")
            if VIA_RECENCY.get(r.get("via"), 0) > VIA_RECENCY.get(s.get("via"), 0):
                s["via"] = r["via"]
            if len(r.get("snippet", "")) > len(s.get("snippet", "")):
                s["snippet"] = r["snippet"]
            for f in EXTRA_FIELDS:
                s.setdefault(f, r.get(f))
            continue
        seen[k] = r
    return list(seen.values())


class SearchOpts(BaseModel):
    q: str
    vpn: bool = True
    page: int = 1
    tab: str = "all"
    expand: list[str] = []        # subset of EXPANSION_KINDS
    spam_filter: bool = True      # stage-1 heuristics always; stage-2 model when assistant is on
    ai_rank: bool = False
    assistant: bool = False
    ft: str = ""                  # files tab: extension(s) or group name
    loc: str = ""                 # shopping tab: zip code or city, typed by the user
    radius: int = 50              # shopping tab: miles (Craigslist)
    specialty: bool = True        # shopping tab: niche vendors / for-sale forums
    backend_down: bool = False    # set when SearXNG/VPN didn't answer at all
    broaden: bool = False         # AI-broadened search (expand: which kinds) with the small uncensored model
    track: bool = True            # mark results that are new since the last identical search (off for chat)
    understand: bool = True       # let the small model read plain-English questions (heuristics always run)
    check: bool = True            # read the pages before listing them; leave out the ones that can't help
    answers: bool = False         # solve math, and look for a short answer the sources agree on
    since: float | None = None    # filled in by freshen()
    new_count: int = 0


def vpn_refusal(q: str) -> dict | None:
    # fail closed: never silently send a "VPN" search out the residential connection
    if not VPN_CONFIGURED():
        return {"q": q, "results": [], "variants": [], "took_ms": 0, "error": "vpn-unavailable",
                "notices": ["VPN egress is not configured on the search server. Turn off 'Search through VPN' "
                            "to search directly, or add a WireGuard config (see the README)."]}
    return None


def thumb(r: dict, vpn: bool) -> str | None:
    return media.proxied(r.get("thumbnail") or r.get("thumbnail_src") or r.get("thumb_src"), vpn)


async def run_search(o: SearchOpts) -> dict:
    t0 = time.time()
    q = o.q.strip()[:400]
    if not q:
        return {"q": q, "results": [], "notices": [], "tab": o.tab}
    if is_guest():
        o.vpn = True                 # guests always search through the VPN
    if o.vpn and (refused := vpn_refusal(q)):
        return refused
    store.note_query(q, current_user())
    handler = {"images": search_images, "videos": search_videos, "news": search_news,
               "research": search_research, "files": search_files, "shopping": search_shopping}.get(o.tab, search_all)
    stale: list[str] = []
    STALE.set(stale)
    solved, out = await asyncio.gather(solve_math(q, o), handler(q, o))
    if solved:
        answers.cancel(out.pop("answer_id", None))
        out["answer"] = solved
    if stale:
        out.setdefault("notices", []).append(
            f"{len(set(stale))} of the searches got no answer from the engines, so their results are the ones "
            "saved from the last time you ran this same search.")
    if o.backend_down and time.time() - STARTED < WARMUP:
        # just woken: SearXNG / the VPN namespace are still coming up. Tell the UI to retry
        # rather than show a half-empty page.
        return {"q": q, "tab": o.tab, "error": "starting", "results": None,
                "notices": ["The search server is still starting; retrying…"]}
    out.update(q=q, tab=o.tab, vpn=o.vpn, took_ms=int((time.time() - t0) * 1000), since=o.since,
               new_count=o.new_count)
    out.setdefault("notices", [])
    return out


async def solve_math(q: str, o: SearchOpts) -> dict | None:
    """Typed math (sums, percentages, units, equations), worked out here without any model."""
    if not o.answers or o.tab != "all" or o.page != 1:
        return None
    return calc.quick(q) or await algebra.solve(q)


# ------------------------------------------------------------------ checked results and short answers

async def check_results(q: str, o: SearchOpts, p: Parsed, results: list[dict], variants: list[str]) -> tuple[list[dict], list[dict], dict]:
    """(results worth listing, ones left out and why, pages read). See answers.check."""
    if not o.check or not results:
        return results, [], {}
    use_model = False
    try:
        use_model = (await assistant.status("expand")).get("state") == "loaded"
    except Exception:
        pass
    liked, _ = store.votes(current_user(), f"{o.tab}|{norm_q(q)}", [rkey(r) for r in results])
    terms = [p.terms, *(content_terms(v) for v in variants)]
    return await answers.check(assistant, q, results, [t for t in terms if t] or [[]], o.vpn, use_model,
                               {r["url"] for r in results if rkey(r) in liked})


def left_out(dropped: list[dict]) -> list[dict]:
    return [basic(r) | {"why": answers.REASONS[r["left_out"]]} for r in dropped[:40]]


ANSWER_TTL = 6 * 3600        # a found answer is kept (encrypted, like saved searches) this long; not for news


async def short_answer(q: str, news: bool, vpn: bool, terms: list[str], kept: list[dict], got: dict) -> dict | None:
    """Runs after the results are shown: a word problem, or a short answer that several sources agree on."""
    key = "ans1:" + hashlib.sha256(json.dumps([current_user(), int(vpn), norm_q(q)]).encode()).hexdigest()
    if not news and (hit := store.cache_get(key, max_age=ANSWER_TTL)) is not None:
        return hit
    found, is_math = None, False
    if answers.maybe_word_problem(q):
        is_math, found = await answers.word_problem(assistant, q)
    if not is_math and answers.wants_answer(q):
        found = await answers.from_sources(assistant, q, answers.pick_sources(kept, got, site_of), terms)
    if found and not news:
        store.cache_put(key, found)
    return found


@app.get("/api/answer/{jid}")
async def api_answer(jid: str):
    """The answer that /api/search said it was still working on ("answer_id"); null when there isn't a sure one."""
    return {"answer": await answers.wait(current_user(), jid)}


def unavailable(o: SearchOpts) -> str:
    o.backend_down = True
    return "Web search is unavailable right now" + (" (VPN route down)" if o.vpn else "")


# ------------------------------------------------------------------ broaden, new results, thumbs-up

async def broaden(q: str, o: SearchOpts, notices: list[str]) -> dict | None:
    """AI-broadened search terms (see Assistant.expand); None when off or the model isn't reachable."""
    if not (o.broaden and o.expand):
        return None
    try:
        return await assistant.expand(q, o.expand)
    except Exception as e:                       # model unavailable -> degrade gracefully
        notices.append(f"Broaden search unavailable ({type(e).__name__}); showing results for your own words only.")
        return None


NEW_MIN_RELEVANCE = 0.3      # a new result must match the query this well to be put first
NEW_MAX = 10                 # ...and at most this many go first
NEW_MIN_GAP = 1800           # engines vary from one minute to the next: only call results new after 30 min


def norm_q(q: str) -> str:
    return " ".join(q.lower().split())


# ------------------------------------------------------------------ reading the query

class Parsed(BaseModel):
    """How a query is searched and ranked. A plain-English question is also searched as keywords, and
    only its content words count for relevance; words the user muted for this query don't count either."""
    terms: list[str]
    keywords: str = ""           # keyword form of a question ("" when it is the query itself)
    question: bool = False
    definition: bool = False     # wants dictionary pages
    ignored: list[str] = []      # typed words that only phrase the question
    muted: list[str] = []
    ai: bool = False


def parse_basic(q: str) -> Parsed:
    question = is_question(q)
    terms = content_terms(q)
    kw = keyword_query(q) if question else ""
    return Parsed(terms=terms, keywords="" if norm_q(kw) == norm_q(q) else kw, question=question,
                  definition=definition_intent(q), ignored=[t for t in dict.fromkeys(_tokens(q)) if t not in terms])


def mute_key(q: str) -> str:
    return f"q|{norm_q(q)}"


UNDERSTAND_WAIT = 8.0
_last_warm = 0.0


async def ai_reading(q: str) -> dict | None:
    """The small model's reading of a question, if it's quick to get: saved, or the model is already loaded.
    Otherwise start loading it for the next search and go on with the heuristics."""
    global _last_warm
    try:
        if (saved := assistant.understood(q)) is not None:
            return saved
        if (await assistant.status("expand")).get("state") != "loaded":
            if time.time() - _last_warm > 120:
                _last_warm = time.time()
                asyncio.create_task(assistant.warm("expand"))
            return None
        return await asyncio.wait_for(assistant.understand(q), UNDERSTAND_WAIT)
    except Exception:
        return None


async def understand(q: str, o: SearchOpts) -> Parsed:
    p = parse_basic(q)
    if o.understand and p.question and len(_tokens(q)) >= 3 and (ai := await ai_reading(q)):
        ignore = set(ai["ignore"])
        terms = [t for t in p.terms if t not in ignore] + [t for t in ai["focus"]
                                                             if t not in p.terms and t not in STOPWORDS]
        p.terms = terms or p.terms
        if ai["query"] and norm_q(ai["query"]) != norm_q(q):
            p.keywords = ai["query"]
        p.definition = p.definition or ai["wants_definition"]
        p.ai = True
    muted = store.muted(current_user(), mute_key(q), list(dict.fromkeys(_tokens(q))))
    if muted:
        p.muted = sorted(muted)
        p.terms = [t for t in p.terms if t not in muted] or p.terms
    p.ignored = [t for t in dict.fromkeys(_tokens(q)) if t not in p.terms and t not in muted]
    return p


def parsed_out(p: Parsed) -> dict | None:
    """What the UI shows under "Searched as": only when the query was read as something other than typed."""
    if not (p.keywords or p.muted or p.ai):
        return None
    return {"keywords": p.keywords, "terms": p.terms, "ignored": p.ignored, "muted": p.muted, "ai": p.ai,
            "definition": p.definition}


def rkey(r: dict) -> str:
    return normalize_url(r["url"])


def ikey(r: dict) -> str:
    return r.get("img_src") or normalize_url(r["url"])


def freshen(o: SearchOpts, q: str, results: list[dict], key=rkey) -> list[dict]:
    """Results this exact search (tab, query, options, page) never returned before are marked new,
    and the relevant ones go first. Results you gave a thumbs-up for this query follow them.
    If nothing relevant is new, the order is the normal ranking. Sites you marked low quality go
    after everything else, and results you gave a thumbs-down for this query go last."""
    me = current_user()
    for r in results:
        r["key"] = key(r)
    liked, disliked = store.votes(me, f"{o.tab}|{norm_q(q)}", [r["key"] for r in results])
    demoted = store.demoted(me, list({site_of(r.get("domain") or domain_of(r["url"])) for r in results}))
    for r in results:
        r["liked"] = r["key"] in liked
        r["disliked"] = r["key"] in disliked
        r["demoted"] = site_of(r.get("domain") or domain_of(r["url"])) in demoted and not r["liked"]
        r["new"] = False
    if o.track:
        qkey = "|".join([o.tab, str(int(o.vpn)), str(o.page), norm_q(q), o.ft.strip().lower(), o.loc.strip().lower(),
                         ",".join(sorted(o.expand)) if o.broaden else ""])
        o.since, new = store.mark_seen(me, qkey, [r["key"] for r in results])
        if o.since is not None and time.time() - o.since < NEW_MIN_GAP:
            o.since, new = None, set()           # quick repeat: recorded, but nothing is called new
        for r in [r for r in results if r["key"] in new and r.get("relevance", 0) >= NEW_MIN_RELEVANCE
                  and not r["disliked"] and not r["demoted"]][:NEW_MAX]:
            r["new"] = True
        o.new_count = sum(r["new"] for r in results)
    bad = [r for r in results if r["disliked"]]
    low = [r for r in results if r["demoted"] and not r["disliked"]]
    rest = [r for r in results if not r["disliked"] and not r["demoted"]]
    return ([r for r in rest if r["new"]] + [r for r in rest if r["liked"] and not r["new"]]
            + [r for r in rest if not r["new"] and not r["liked"]] + low + bad)


VOTE_REASONS = ("", "irrelevant", "wrong-word", "low-quality")


class VoteIn(BaseModel):
    tab: str
    q: str
    key: str
    vote: int = 1                 # 1 = thumbs up, -1 = thumbs down, 0 = take it back
    reason: str = ""              # for a thumbs-down (and to undo one): see VOTE_REASONS
    words: list[str] = []         # wrong-word: the query words results shouldn't focus on
    page: str = ""                # low-quality: the page whose site to demote (images: key is the image)


def _http_url(u: str) -> bool:
    return len(u) <= 2000 and u.startswith(("http://", "https://"))


@app.post("/api/vote")
async def vote(v: VoteIn):
    q = norm_q(v.q)[:400]
    if (v.tab not in TABS or not q or not _http_url(v.key) or v.vote not in (-1, 0, 1)
            or v.reason not in VOTE_REASONS or len(v.words) > 12 or (v.page and not _http_url(v.page))):
        raise HTTPException(400)
    me = current_user()
    store.vote(me, f"{v.tab}|{q}", v.key, v.vote)
    if v.reason == "wrong-word":
        typed = set(_tokens(q))
        for w in dict.fromkeys(w.lower().strip() for w in v.words):
            if w in typed:
                store.mute(me, mute_key(q), w, v.vote < 0)
    elif v.reason == "low-quality":
        store.demote(me, site_of(domain_of(v.page or v.key)), v.vote < 0)
    return {"ok": True}


class MuteIn(BaseModel):
    q: str
    word: str
    on: bool = False


@app.post("/api/mute")
async def mute(m: MuteIn):
    """Mute or unmute one word of a query (the "Searched as" line lets you take a mute back)."""
    q = norm_q(m.q)[:400]
    w = m.word.lower().strip()
    if not q or w not in set(_tokens(q)):
        raise HTTPException(400)
    store.mute(current_user(), mute_key(q), w, m.on)
    return {"ok": True}


def broadened_out(b: dict | None) -> dict | None:
    return b if b and (b.get("queries") or any(b.get(k) for k in ("synonyms", "related", "disambiguations",
                                                                   "word_forms"))) else None


async def search_all(q: str, o: SearchOpts) -> dict:
    notices: list[str] = []
    p, b = await asyncio.gather(understand(q, o), broaden(q, o, notices))
    variants = [x["query"] for x in b["queries"]] if b else []

    news = news_intent(q)
    # Every search asks the engines again; pages from other past searches are never mixed in.
    plan = search_plan(q, variants, news, o.page, p.keywords)
    batches = await asyncio.gather(*(metasearch(sq, o.vpn, o.page, via, cat, tr) for sq, via, cat, tr in plan))
    results = merge([r for b in batches for r in (b or [])])
    if all(b is None for b in batches):
        notices.append(unavailable(o))
    if o.spam_filter:
        results = [r for r in results if spam_score(r) < 1.0]
    results = rank(q, results, variants, news, p=p)
    results, dropped, got = await check_results(q, o, p, results, variants)
    if got:
        results = diversify(results, q, penalty=0.3, cap=3)      # pages that contain the answer have moved up
    answer_id = None
    if o.answers and o.page == 1 and (answers.wants_answer(q) or answers.maybe_word_problem(q)):
        answer_id = answers.start(current_user(), short_answer(q, news, o.vpn, p.terms, list(results), got))

    if o.assistant and (o.spam_filter or o.ai_rank):
        try:
            results = await assistant.judge(q, results, spam=o.spam_filter, rank=o.ai_rank)
        except Exception as e:
            notices.append(f"AI filter skipped ({type(e).__name__}).")

    results = freshen(o, q, results)
    return {"variants": variants, "broadened": broadened_out(b), "parsed": parsed_out(p), "answer_id": answer_id,
            "results": [basic(r) for r in results[:40]], "left_out": left_out(dropped), "notices": notices, "news": news}


def basic(r: dict) -> dict:
    return {k: r.get(k) for k in ("url", "title", "snippet", "domain", "source", "kind", "score", "filtered",
                                  "key", "new", "liked", "disliked", "demoted", "answers")} \
        | {"age": age_label(age_hours(r.get("published")))}


# ------------------------------------------------------------------ ranking policy (All tab)

SIDE_QUERIES = ("community", "qa", "forum")
SOURCE_BOOST = {"expert": 0.35, "news": 0.25, "reference": 0.2, "stackexchange": 0.1,
                "reddit": 0.0, "forum": 0.0, "web": 0.0, "dictionary": 0.0}
VIA_RECENCY = {"news-day": 0.45, "news-week": 0.3, "recent-month": 0.15, "news-month": 0.15}
KIND_CAPS = {"reddit": 4, "stackexchange": 4, "forum": 4, "reference": 2, "dictionary": 2}
SIDE_MIN_RELEVANCE = 0.3       # community/reference results must actually match the query to be shown


def search_plan(q: str, variants: list[str], news: bool, page: int, keywords: str = "") -> list[tuple]:
    """(query, via, categories, time_range) for each SearXNG request. A question is searched as typed
    (the big engines read questions well) and as keywords; side queries use the keywords."""
    kq = keywords or q
    plan = [(v, "main", None, None) for v in dict.fromkeys([q, *([keywords] if keywords else []), *variants])]
    if page == 1:
        plan += [
            (f"{kq} site:reddit.com", "community", None, None),  # SearXNG has no Reddit engine; site: works on Bing/Brave/Google
            (kq, "qa", "q&a", None),                             # Stack Exchange engines (direct API search)
            (f"{kq} forum", "forum", None, None),                # dedicated topic forums
        ]
    if news:
        plan += [
            (q, "news-day", "news", "day"),
            (q, "news-week", "news", "week"),
            (q, "recent-month", None, "month"),
        ]
    return plan


FOCUS_MIN_COVERAGE = 0.34      # a result matching less than this share of a long query's content words...
FOCUS_PENALTY = 0.3            # ...loses this much (it's probably about one word of the query, not the query)


def rank(q: str, results: list[dict], variants: list[str], news: bool, caps: dict | None = None,
         diverse: bool = True, p: Parsed | None = None) -> list[dict]:
    p = p or parse_basic(q)
    for r in results:
        r["kind"] = classify(r["url"], r["domain"])
        rel = similarity(q, r, variants, p.terms)
        r["relevance"] = rel
        r["coverage"] = cov = coverage(p.terms, r)
        score = rel + SOURCE_BOOST.get(r["kind"], 0.0)
        if r["kind"] == "dictionary" and p.definition:
            score += 0.3
        elif len(p.terms) >= 3 and cov < FOCUS_MIN_COVERAGE:
            score -= FOCUS_PENALTY
        score += 0.08 * r.get("dupes", 0)
        score += max(0.0, 0.2 - 0.01 * r.get("src_rank", 20))
        if news:
            if r["kind"] == "news":
                score += 0.25                     # outlets matter more when the query is about events
            h = age_hours(r.get("published"))
            if h is not None:
                score += 0.6 if h <= 24 else 0.4 if h <= 168 else 0.2 if h <= 744 else (-0.2 if h > 8760 else 0)
            else:
                score += VIA_RECENCY.get(r.get("via"), 0.0)
        r["score"] = round(score, 4)

    def eligible(r: dict) -> bool:
        if r["kind"] == "dictionary" and not p.definition and r["coverage"] < 1:
            return False                  # a definition of one word of the query doesn't answer the query
        side = r.get("via") in SIDE_QUERIES or r["kind"] in ("reddit", "stackexchange", "forum", "reference")
        return not side or r["relevance"] >= SIDE_MIN_RELEVANCE

    ordered = sorted((r for r in results if eligible(r)), key=lambda r: r["score"], reverse=True)
    ordered = apply_caps(ordered, KIND_CAPS if caps is None else caps, "kind")
    return diversify(ordered, q, penalty=0.3, cap=3) if diverse else ordered


# ------------------------------------------------------------------ site diversity

_SLD = {"co", "com", "org", "net", "ac", "gov", "edu", "ne", "or", "go"}


def site_of(domain: str) -> str:
    """Registrable part of a host, roughly: en.m.wikipedia.org -> wikipedia.org, a.b.co.uk -> b.co.uk."""
    parts = domain.lower().split(".")
    if len(parts) >= 3 and parts[-2] in _SLD and len(parts[-1]) == 2:
        return ".".join(parts[-3:])
    return ".".join(parts[-2:])


def named_sites(q: str) -> set[str]:
    """Sites the query asks for by name ("arch wiki", "site:reddit.com"); those may fill more slots."""
    words = {w for w in re.findall(r"[a-z0-9]+", q.lower()) if len(w) >= 3}
    named = {site_of(d) for d in re.findall(r"site:([a-z0-9.-]+)", q.lower())}
    return named | {f"name:{w}" for w in words}


def diversify(results: list[dict], q: str, penalty: float, cap: int, named_cap: int = 12) -> list[dict]:
    """Re-rank so a broad spread of relevant sites shows up: each further result from a site already
    shown costs `penalty` per earlier result from it, and a site gets at most `cap` places before
    every other result has been placed (more when the query names that site). Results over a cap
    are kept, after everything else, rather than dropped."""
    named = named_sites(q)

    def is_named(site: str) -> bool:
        return site in named or f"name:{site.split('.')[0]}" in named

    remaining = sorted(results, key=lambda r: r["score"], reverse=True)
    counts: dict[str, int] = {}
    out, overflow = [], []
    while remaining:
        best_i, best_v = None, None
        for i, r in enumerate(remaining):
            if best_v is not None and r["score"] <= best_v:
                break                                # sorted: nothing further down can win
            s = site_of(r["domain"])
            n = counts.get(s, 0)
            nm = is_named(s)
            if n >= (named_cap if nm else cap):
                continue
            v = r["score"] - penalty * n * (0.3 if nm else 1.0)
            if best_v is None or v > best_v:
                best_i, best_v = i, v
        if best_i is None:                           # only over-cap sites left
            overflow = remaining
            break
        r = remaining.pop(best_i)
        s = site_of(r["domain"])
        counts[s] = counts.get(s, 0) + 1
        out.append(r)
    return out + overflow


def apply_caps(ordered: list[dict], caps: dict, field: str) -> list[dict]:
    counts: dict[str, int] = {}
    capped = []
    for r in ordered:                            # don't let any one source flood the page
        cap = caps.get(r.get(field))
        if cap is not None:
            counts[r[field]] = counts.get(r[field], 0) + 1
            if counts[r[field]] > cap:
                continue
        capped.append(r)
    return capped


# ------------------------------------------------------------------ other tabs

async def search_news(q: str, o: SearchOpts) -> dict:
    notices: list[str] = []
    p, bx = await asyncio.gather(understand(q, o), broaden(q, o, notices))
    variants = [x["query"] for x in bx["queries"]] if bx else []
    kq = p.keywords or q
    plan = [(kq, "news-day", "news", "day"), (kq, "news-week", "news", "week"),
            (kq, "news-month", "news", "month"), (q, "news", "news", None)]
    plan += [(v, "news-week", "news", "week") for v in variants]
    batches = await asyncio.gather(*(metasearch(sq, o.vpn, o.page, via, c, tr) for sq, via, c, tr in plan))
    results = merge([r for b in batches for r in (b or [])])
    if o.spam_filter:
        results = [r for r in results if spam_score(r) < 1.0]
    results = rank(q, results, variants, news=True, caps={}, diverse=False, p=p)
    results, dropped, _ = await check_results(q, o, p, results, variants)
    results = freshen(o, q, diversify(results, q, penalty=0.2, cap=4))
    out = [basic(r) | {"thumb": thumb(r, o.vpn)} for r in results[:50]]
    if all(b is None for b in batches):
        notices.append(unavailable(o))
    return {"results": out, "news": True, "variants": variants, "broadened": broadened_out(bx),
            "parsed": parsed_out(p), "left_out": left_out(dropped), "notices": notices}


IMG_PAGES = 2            # SearXNG pages fetched per Images page: a bigger pool gives more sites to draw on


async def image_candidates(queries: list[str], vpn: bool, page: int = 1, reuse: float = 0) -> tuple[list[dict], bool]:
    """Merged image results for one or more queries; second value is True if every request failed."""
    reqs = [(sq, p) for sq in dict.fromkeys(x for x in queries if x)
            for p in range((page - 1) * IMG_PAGES + 1, page * IMG_PAGES + 1)]
    batches = await asyncio.gather(*(metasearch(sq, vpn, p, "images", "images", reuse=reuse) for sq, p in reqs))
    raw = []
    for (_, p), b in zip(reqs, batches):
        for r in b or []:
            r["src_rank"] = r.get("src_rank", 0) + 60 * ((p - 1) % IMG_PAGES)   # later pages rank lower
            raw.append(r)
    return merge(raw, key=lambda r: r.get("img_src") or normalize_url(r["url"])), all(b is None for b in batches)


def image_score(q: str, r: dict, variants: list[str] = (), terms: list[str] | None = None) -> float:
    """Keyword relevance first, then agreement between engines, engine position and recency."""
    rel = similarity(q, r, variants, terms)
    r["relevance"] = rel
    score = rel + 0.1 * r.get("dupes", 0) + max(0.0, 0.3 - 0.005 * r.get("src_rank", 60))
    if rel == 0:
        score -= 0.3                             # no query word anywhere: after the ones that match
    h = age_hours(r.get("published"))
    if h is not None:
        score += 0.1 if h <= 744 else 0.05 if h <= 8760 else -0.05 if h > 5 * 8760 else 0
    return round(score, 4)


async def search_images(q: str, o: SearchOpts) -> dict:
    notices: list[str] = []
    p, bx = await asyncio.gather(understand(q, o), broaden(q, o, notices))
    variants = [x["query"] for x in bx["queries"]] if bx else []
    # a question is searched as keywords only: image engines match words in file names and captions
    results, failed = await image_candidates([p.keywords or q, *variants], o.vpn, o.page)
    for r in results:
        r["score"] = image_score(q, r, variants, p.terms)
    results = [r for r in results if thumb(r, o.vpn) or media.proxied(r.get("img_src"), o.vpn)]
    results = freshen(o, q, diversify(results, q, penalty=0.2, cap=4, named_cap=30), key=ikey)
    shown = [image_out(r, o.vpn) for r in results][:100]
    if failed:
        notices.append(unavailable(o))
    return {"results": shown, "variants": variants, "broadened": broadened_out(bx), "parsed": parsed_out(p),
            "notices": notices}


def image_out(r: dict, vpn: bool) -> dict:
    return {"url": r["url"], "title": r.get("title", ""), "domain": r["domain"],
            "thumb": thumb(r, vpn) or media.proxied(r.get("img_src"), vpn),
            "img": media.proxied(r.get("img_src"), vpn), "img_url": r.get("img_src"),
            "thumb_url": r.get("thumbnail") or r.get("thumbnail_src"),
            "resolution": r.get("resolution"), "format": r.get("img_format"),
            "key": r.get("key") or ikey(r), "new": r.get("new", False), "liked": r.get("liked", False),
            "disliked": r.get("disliked", False), "demoted": r.get("demoted", False)}


async def search_videos(q: str, o: SearchOpts) -> dict:
    notices: list[str] = []
    p, bx = await asyncio.gather(understand(q, o), broaden(q, o, notices))
    variants = [x["query"] for x in bx["queries"]] if bx else []
    batches = await asyncio.gather(*(metasearch(sq, o.vpn, o.page, "videos", "videos")
                                     for sq in dict.fromkeys([q, *([p.keywords] if p.keywords else []), *variants])))
    results = merge([r for b in batches for r in (b or [])])
    if o.spam_filter:
        results = [r for r in results if spam_score(r) < 1.0]
    for r in results:
        r["relevance"] = similarity(q, r, variants, p.terms)
        r["score"] = r["relevance"] + 0.1 * r.get("dupes", 0) + max(0.0, 0.2 - 0.005 * r.get("src_rank", 40))
    results = freshen(o, q, diversify(results, q, penalty=0.1, cap=8))   # video hosts are few; a softer spread
    out = [basic(r) | {"thumb": thumb(r, o.vpn), "length": fmt_length(r.get("length")), "author": r.get("author")}
           for r in results[:60]]
    if all(b is None for b in batches):
        notices.append(unavailable(o))
    return {"results": out, "variants": variants, "broadened": broadened_out(bx), "parsed": parsed_out(p),
            "notices": notices}


def fmt_length(v) -> str | None:
    if v in (None, ""):
        return None
    if isinstance(v, (int, float)):
        s = int(v)
        return f"{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}" if s >= 3600 else f"{s // 60}:{s % 60:02d}"
    return str(v)


def paced_search(o: SearchOpts):
    async def s(q, via, cats, eng):
        # many site: queries per search: reuse an identical answer for a while so engines don't rate-limit us
        return await metasearch(q, o.vpn, o.page, via, cats, None, eng, reuse=PACED_TTL)
    return s


async def search_research(q: str, o: SearchOpts) -> dict:
    direct, paced = verticals.research_plan(q)
    got_direct, got_paced = await asyncio.gather(
        asyncio.gather(*(metasearch(sq, o.vpn, o.page, via, c) for sq, via, c in direct)),
        verticals.run_paced(paced, paced_search(o)))
    batches = list(got_direct) + list(got_paced)
    results = merge([r for b in batches for r in (b or [])])
    if o.spam_filter:
        results = [r for r in results if spam_score(r) < 1.0]
    for r in results:
        r["kind"] = verticals.research_kind(r["url"], r["domain"], r.get("template"))
        r["relevance"] = similarity(q, r)
        r["score"] = round(r["relevance"] + verticals.RESEARCH_BOOST[r["kind"]] + 0.08 * r.get("dupes", 0)
                           + max(0.0, 0.2 - 0.01 * r.get("src_rank", 20)), 4)
    results = [r for r in results if r["relevance"] >= 0.2 or r["kind"] == "paper"]
    results = apply_caps(sorted(results, key=lambda r: r["score"], reverse=True), {"reference": 2}, "kind")
    results = freshen(o, q, results)
    out = []
    for r in results[:60]:
        authors = r.get("authors")
        if isinstance(authors, list):
            authors = ", ".join(authors[:4]) + (" et al." if len(authors) > 4 else "")
        out.append(basic(r) | {"authors": authors, "journal": r.get("journal") or r.get("publisher"),
                               "doi": r.get("doi"), "pdf": r.get("pdf_url"), "isbn": r.get("isbn")})
    return {"results": out, "notices": [unavailable(o)] if all(b is None for b in batches) else []}


async def search_files(q: str, o: SearchOpts) -> dict:
    exts, group = verticals.parse_exts(o.ft)
    plan = verticals.file_plan(q, exts, group)
    batches = await verticals.run_paced(plan, paced_search(o))
    results = merge([r for b in batches for r in (b or [])])
    if o.spam_filter:
        results = [r for r in results if spam_score(r) < 1.0]
    for r in results:
        r["kind"] = verticals.file_kind(r["url"], r.get("title", ""), r["domain"], exts)
        if r["kind"] == "file" and (dl := verticals.direct_link(r["url"])):
            r["download"] = dl                   # e.g. GitHub /blob/ viewer page -> /raw/ file
        r["relevance"] = similarity(q, r)
        r["score"] = round(r["relevance"] + verticals.FILE_BOOST[r["kind"]] + 0.08 * r.get("dupes", 0), 4)
    # No per-site caps here on purpose: one host can legitimately have every matching file.
    results = [r for r in results if r["relevance"] >= 0.15 or r["kind"] == "file"]
    results.sort(key=lambda r: r["score"], reverse=True)
    results = freshen(o, q, results)[:100]
    await probe_files([r for r in results if r["kind"] == "file"][:20], o.vpn)
    out = []
    for r in results:
        path = urlsplit(r["url"]).path
        ext = path.rsplit(".", 1)[-1].lower() if "." in path.rsplit("/", 1)[-1] else None
        out.append(basic(r) | {"ext": ext if r["kind"] == "file" else None, "size": r.get("size"),
                               "ctype": r.get("ctype"), "download": r.get("download")})
    notices = [unavailable(o)] if all(b is None for b in batches) else []
    return {"results": out, "notices": notices, "exts": exts, "queries": len(plan)}


async def probe_files(items: list[dict], vpn: bool) -> None:
    """HEAD the direct links (through the VPN when on) to show size/type and catch links that
    actually lead to an HTML page. Low concurrency, short timeout."""
    sem = asyncio.Semaphore(4)
    try:
        c = net.client(vpn)
    except net.VPNDown:
        return

    async def one(r: dict):
        async with sem:
            try:
                h = await c.head(r.get("download") or r["url"], timeout=4)
            except httpx.HTTPError:
                return
            ct = h.headers.get("content-type", "").split(";")[0]
            if h.status_code < 400:
                r["ctype"] = ct or None
                if (n := h.headers.get("content-length", "")).isdigit():
                    r["size"] = int(n)
                if ct == "text/html":
                    r["kind"] = "host"     # it's a landing/download page, not the file itself
    await asyncio.gather(*(one(r) for r in items))


async def search_shopping(q: str, o: SearchOpts) -> dict:
    notices: list[str] = []
    where = None
    if o.loc.strip():
        try:
            where = await shopping.resolve_location(o.loc, o.vpn)
            if not where:
                notices.append(f"Couldn't match “{o.loc}” to a Craigslist area - try a 5-digit zip code.")
        except (httpx.HTTPError, net.VPNDown):
            notices.append("Couldn't load the Craigslist area list; local listings skipped.")
    else:
        notices.append("Add a zip code or city in the shopping options to include local Craigslist listings.")

    async def cl():
        if not where:
            return []
        try:
            items = await shopping.craigslist(q, where, max(5, min(o.radius, 250)), o.vpn)
            if not items:
                notices.append(f"No Craigslist listings match “{q}” near {where['label']}"
                               + (f" ({o.radius} mi)." if where["kind"] == "zip" else "."))
            return items
        except (httpx.HTTPError, net.VPNDown) as e:
            notices.append(f"Craigslist didn't answer ({type(e).__name__}).")
            return []

    async def ebay():
        if not shopping.ebay_api_enabled():
            return []
        try:
            return await shopping.ebay_api(q, where.get("zip") if where else None, o.vpn, o.page)
        except (httpx.HTTPError, net.VPNDown, KeyError) as e:
            notices.append(f"eBay API error ({type(e).__name__}); using eBay pages from web search.")
            return None

    plan = [(sq, via, None) for sq, via in shopping.plan(q, not shopping.ebay_api_enabled(), o.specialty)]
    cl_items, ebay_items, batches = await asyncio.gather(cl(), ebay(), verticals.run_paced(plan, paced_search(o)))
    if ebay_items is None:      # API failed -> one paced web query for eBay instead
        ebay_items = []
        batches += await verticals.run_paced([(f"{q} site:ebay.com/itm", "ebay", None)], paced_search(o))
    if not shopping.ebay_api_enabled():
        notices.append("eBay prices come from web-search snippets. For live listings with shipping quotes, add free "
                       "eBay developer keys (see docs/STATUS.md).")
    web = [r for b in batches for r in (b or [])]
    if o.spam_filter:
        web = [r for r in web if spam_score(r) < 1.0]
    for r in web:
        r["shop"] = shopping.shop_of(r["domain"])
        if r["shop"] == "shop" and r.get("via") in ("vendor-forum", "maker"):
            r["shop"] = "forum" if classify(r["url"], r["domain"]) in ("forum", "reddit") else "maker"
        for k, v in shopping.extract(f"{r.get('title', '')} {r.get('snippet', '')}").items():
            r.setdefault(k, v)
    for r in cl_items + ebay_items:
        r.setdefault("domain", domain_of(r["url"]))
        r.setdefault("source", "web")
    results = merge(cl_items + ebay_items + web)
    state = where.get("state") if where else None
    for r in results:
        r["relevance"] = similarity(q, r)
        local = r["shop"] == "craigslist"
        r["score"] = round(r["relevance"] + (0.3 if r.get("price") is not None else 0)
                           + (0.1 if r.get("shipping") is not None else 0) + (0.2 if local else 0)
                           + (0.15 if r.get("via") == "ebay-api" else 0)
                           - (0.3 if r["shop"] == "ebay" and "/itm/" not in r["url"] else 0)   # category/search pages
                           + max(0.0, 0.15 - 0.005 * r.get("src_rank", 30)), 4)
        shopping.estimate(r, state)
    results = [r for r in results if r["relevance"] >= 0.25 or r["shop"] in ("craigslist", "ebay")]
    results = apply_caps(sorted(results, key=lambda r: r["score"], reverse=True),
                         {"craigslist": 15, "ebay": 15, "forum": 6, "maker": 6, "shop": 10,
                          **{s: 6 for s in ("amazon", "walmart", "etsy", "alibaba", "aliexpress", "mercari",
                                            "target", "bestbuy", "newegg", "offerup")}}, "shop")
    results = freshen(o, q, results)
    out = []
    for r in results[:80]:
        out.append(basic(r) | {k: r.get(k) for k in ("shop", "price", "price_max", "shipping", "moq", "location",
                                                     "est_tax", "est_total", "tax_note")}
                   | {"thumb": thumb(r, o.vpn)})
    if all(b is None for b in batches) and not cl_items and not ebay_items:
        notices.append(unavailable(o))
    return {"results": out, "notices": notices, "handoffs": [shopping.marketplace_link(q)],
            "where": where and {"label": where["label"], "state": state}}


# ------------------------------------------------------------------ API

def _bool(v: str | None, default: bool) -> bool:
    return default if v is None else v.lower() in ("1", "true", "on", "yes")


@app.get("/api/search")
async def api_search(request: Request, q: str = Query("", max_length=400), page: int = 1,
                     vpn: str | None = None, assistant: str | None = None, expand: str = "",
                     spam: str | None = None, rank: str | None = None, tab: str = "all",
                     ft: str = Query("", max_length=60), loc: str = Query("", max_length=80),
                     radius: int = 50, specialty: str | None = None, broaden: str | None = None,
                     understand: str | None = None, check: str | None = None, answers: str | None = None):
    o = SearchOpts(q=q, page=max(1, min(page, 10)), vpn=_bool(vpn, True), assistant=_bool(assistant, False),
                   expand=[e for e in expand.split(",") if e in EXPANSION_KINDS], tab=tab if tab in TABS else "all",
                   spam_filter=_bool(spam, True), ai_rank=_bool(rank, False), ft=ft, loc=loc, radius=radius,
                   specialty=_bool(specialty, True), broaden=_bool(broaden, False),
                   understand=_bool(understand, True), check=_bool(check, True), answers=_bool(answers, False))
    return await run_search(o)


@app.get("/api/assistant/status")
async def assistant_status(which: str = "assist"):
    return await assistant.status("expand" if which == "expand" else "assist")


@app.post("/api/assistant/warm")
async def assistant_warm(which: str = "assist"):
    """Start loading a model in the background (the UI calls this when a switch that needs it is turned on)."""
    async def go():
        try:
            await assistant.warm("expand" if which == "expand" else "assist")
        except httpx.HTTPError:
            pass
    asyncio.create_task(go())
    return {"ok": True}


@app.get("/api/img")
async def img_proxy(u: str, v: int = 1, s: str = ""):
    """Thumbnail proxy: only URLs this server signed, only images, size-capped."""
    vpn = bool(v)
    if not media.check(u, vpn, s):
        raise HTTPException(403)
    try:
        data, ctype = await fetch_image(u, vpn)
    except net.VPNDown:
        raise HTTPException(503, "VPN down")
    except (httpx.HTTPError, ValueError):
        raise HTTPException(502)
    return Response(data, media_type=ctype, headers={"Cache-Control": "private, max-age=86400"})


MAX_IMG = 8 * 1024 * 1024


async def fetch_image(url: str, vpn: bool, timeout: float = 10) -> tuple[bytes, str]:
    if not media.fetchable(url):
        raise ValueError("host forbids proxying")
    async with net.client(vpn).stream("GET", url, timeout=timeout) as r:
        r.raise_for_status()
        ctype = r.headers.get("content-type", "").split(";")[0].strip()
        if not ctype.startswith("image/") or ctype == "image/svg+xml":   # SVG can carry script
            raise ValueError("not an image")
        buf = bytearray()
        async for chunk in r.aiter_bytes():
            buf += chunk
            if len(buf) > MAX_IMG:
                raise ValueError("too large")
    return bytes(buf), ctype


@app.post("/api/image-search")
async def image_search(file: UploadFile = File(...), q: str = Form(""), vpn: str = Form("1")):
    """Reverse image search, privately: the uploaded image never leaves this machine. The local
    vision model describes it, we image-search that description, then compare every result's
    thumbnail to the upload with a perceptual hash to surface copies and near-copies."""
    t0 = time.time()
    use_vpn = _bool(vpn, True) or is_guest()
    if use_vpn and (refused := vpn_refusal(q)):
        return refused
    data = await file.read(MAX_IMG + 1)
    if len(data) > MAX_IMG:
        raise HTTPException(413, "image too large (8 MB max)")
    try:
        img = await asyncio.to_thread(media.open_image, data)
    except Exception:
        raise HTTPException(400, "not a readable image")
    ref = media.phash(img)
    notices = []
    try:
        desc = await assistant.describe_image(media.to_jpeg_b64(img), q.strip()[:200])
    except VisionUnsupported:
        return {"results": [], "tab": "images", "error": "no-vision", "took_ms": 0, "notices": [
            f"The assistant model ({ASSIST_MODEL}) can't read images. Load a vision model in LM Studio and set "
            "SHARXEARCH_ASSIST_MODEL to it to use image upload."]}
    except (httpx.HTTPError, ValueError, KeyError) as e:
        return {"results": [], "tab": "images", "error": "assistant", "took_ms": 0, "notices": [
            f"Image search needs the local assistant model, which isn't reachable ({type(e).__name__})."]}
    query = " ".join(x for x in (desc.get("query", ""), q.strip()) if x)[:300] or desc.get("description", "")[:120]
    o = SearchOpts(q=query, vpn=use_vpn, tab="images")
    res = await search_images(query, o)
    # perceptual-hash every thumbnail against the upload (server-side fetch, VPN-routed)
    await hash_match(ref, res["results"], use_vpn, 60)
    # visual matches first (closest first); everything else keeps its relevance order
    results = sorted(res["results"], key=lambda r: (not r.get("match"), r.get("distance", 99) if r.get("match") else 0))
    notices += res.get("notices", [])
    return {"q": query, "tab": "images", "vpn": use_vpn, "results": results, "notices": notices,
            "described": desc.get("description"), "visible_text": desc.get("visible_text"),
            "took_ms": int((time.time() - t0) * 1000)}


async def hash_match(ref: int, results: list[dict], vpn: bool, limit: int) -> None:
    """Fetch each result's image (server-side, VPN-routed when on) and compare its perceptual hash
    with `ref`: sets r["distance"] and r["match"] ("same" / "similar" / None)."""
    sem = asyncio.Semaphore(8)

    async def compare(r: dict):
        h = None
        async with sem:
            # the hash is taken at 32x32, so the thumbnail does when the full image is refused or too slow
            for src in dict.fromkeys(x for x in (r.get("img_url"), r.get("thumb_url")) if x):
                try:
                    b, _ = await fetch_image(src, vpn, timeout=6)
                    h = media.phash(await asyncio.to_thread(media.open_image, b))
                    break
                except Exception:
                    continue
        if h is None:
            return
        d = media.hamming(ref, h)
        r["distance"] = d
        r["match"] = "same" if d <= 8 else "similar" if d <= 16 else None
    await asyncio.gather(*(compare(r) for r in results[:limit]))


_IMG_NOISE = re.compile(
    r"\b(stock|photos?|images?|pictures?|pics?|free|download|hd|4k|jpe?g|png|webp|gif|wallpapers?|royalty|vectors?|"
    r"illustrations?|clipart|pinterest|alamy|shutterstock|getty|istock|dreamstime|depositphotos|123rf|adobe|"
    r"high resolution|resolution|\d{3,4}x\d{3,4})\b", re.I)


def image_terms(text: str, limit: int = 8) -> str:
    """Search words from an image title or file name, without stock-site and file-format noise."""
    text = re.sub(r"%[0-9a-f]{2}", " ", text, flags=re.I)
    text = _IMG_NOISE.sub(" ", re.sub(r"[_+-]+", " ", text))
    words = [w for w in re.split(r"[^\w']+", text) if len(w) > 1 and not w.isdigit()]
    return " ".join(list(dict.fromkeys(w.lower() for w in words))[:limit])


@app.get("/api/image-similar")
async def image_similar(u: str = Query(..., max_length=2000), s: str = "", v: int = 1, mode: str = "similar",
                        title: str = Query("", max_length=300), q: str = Query("", max_length=400),
                        page_url: str = Query("", max_length=2000), t: str = Query("", max_length=2000),
                        ts: str = ""):
    """From an image in the results: "similar" finds images like it, "copies" finds other sites
    that carry the same image. Candidates come from image searches on its title / file name (and
    the local vision model's description if that model is already loaded), then every candidate is
    compared with the original by perceptual hash. Only images this server signed are fetched."""
    t0 = time.time()
    use_vpn = bool(v) or is_guest()
    if use_vpn and (refused := vpn_refusal(q)):
        return refused
    mode = "copies" if mode == "copies" else "similar"
    ref, ref_src, notices, data = None, None, [], None
    for src, sig in ((u, s), (t, ts)):           # full image, else its thumbnail (both must be ours)
        if ref is None and src and sig and media.check(src, bool(v), sig) and bool(v) == use_vpn:
            try:
                data, _ = await fetch_image(src, use_vpn, timeout=8)
                ref, ref_src = media.phash(await asyncio.to_thread(media.open_image, data)), src
            except Exception:
                data, ref = None, None
    stem = image_terms(urlsplit(u).path.rsplit("/", 1)[-1].rsplit(".", 1)[0], 6)
    words = image_terms(title) or q.strip()
    described = None
    if mode == "similar" and data is not None and (await assistant.status()).get("state") == "loaded":
        try:                                     # only if already in memory: never wait for a model load
            img = await asyncio.to_thread(media.open_image, data)
            desc = await asyncio.wait_for(assistant.describe_image(media.to_jpeg_b64(img)), 25)
            described = (desc.get("query") or "").strip()[:200] or None
        except Exception:
            described = None
    queries = [described, words] if mode == "similar" else [words, stem, q.strip()]
    results, failed = await image_candidates(queries, use_vpn, 1, reuse=3600)
    if failed:
        notices.append(unavailable(SearchOpts(q=q or words or "image", vpn=use_vpn)))
    same_page = normalize_url(page_url) if page_url.startswith(("http://", "https://")) else None
    results = [r for r in results if r.get("img_src") != u
               and not (mode == "copies" and same_page and normalize_url(r["url"]) == same_page)]
    basis = described or words or q
    for r in results:
        r["score"] = image_score(basis, r)
    results = diversify(results, basis, penalty=0.2, cap=4, named_cap=30)
    shown = [x for x in (image_out(r, use_vpn) for r in results) if x["thumb"]][:100]
    if ref is None:
        if mode == "copies":
            notices.append("The original image couldn't be loaded for comparison, so copies can't be confirmed.")
            shown = []
        else:
            notices.append("The original image couldn't be loaded, so these are matched by its title only.")
    else:
        await hash_match(ref, shown, use_vpn, 90 if mode == "copies" else 60)
        if mode == "copies":
            per_site: dict[str, dict] = {}       # closest copy on each site, closest first
            for r in sorted((r for r in shown if r.get("distance", 99) <= 10), key=lambda r: r["distance"]):
                per_site.setdefault(site_of(r["domain"]), r)
            shown = list(per_site.values())
        else:                                    # look-alikes first, then the rest in relevance order
            shown.sort(key=lambda r: (not r.get("match"), r.get("distance", 99) if r.get("match") else 0))
        if mode == "copies" and not shown:
            notices.append("No other copies of this image turned up in the image searches.")
    return {"q": basis, "tab": "images", "vpn": use_vpn, "results": shown, "notices": notices,
            # only re-sign the URL whose signature was verified above: /api/img must stay a closed proxy
            "similar_to": {"mode": mode, "title": title, "thumb": media.proxied(ref_src, use_vpn) if ref_src else None,
                           "searched": [x for x in dict.fromkeys(queries) if x]},
            "took_ms": int((time.time() - t0) * 1000)}


class ChatIn(BaseModel):
    messages: list[dict]
    web: bool = True
    vpn: bool = True


@app.post("/api/chat")
async def chat(body: ChatIn):
    msgs = [{"role": m["role"], "content": str(m.get("content", ""))[:8000]}
            for m in body.messages if m.get("role") in ("user", "assistant")][-20:]
    if not msgs or msgs[-1]["role"] != "user":
        raise HTTPException(400, "last message must be from the user")

    async def events():
        sources = []
        if body.web:
            if is_guest():
                body.vpn = True
            if body.vpn and not VPN_CONFIGURED():
                yield sse("notice", "VPN is down, so no web results were used for this answer.")
            else:
                try:
                    res = await run_search(SearchOpts(q=msgs[-1]["content"][:400], vpn=body.vpn, track=False))
                    sources = [{"title": r["title"], "url": r["url"], "snippet": r.get("snippet", "")}
                               for r in res["results"][:8]]
                except Exception as e:
                    yield sse("notice", f"Web lookup failed ({type(e).__name__}); answering from the model alone.")
        yield sse("sources", sources)
        try:
            async for piece in assistant.chat_stream(msgs, sources):
                yield sse("delta", piece)
        except httpx.HTTPError as e:
            yield sse("error", f"The local model isn't reachable ({type(e).__name__}). Is LM Studio running?")
        yield sse("done", "")
    return StreamingResponse(events(), media_type="text/event-stream", headers={"Cache-Control": "no-cache"})


def sse(event: str, data) -> str:
    return f"event: {event}\ndata: {json.dumps(data)}\n\n"


@app.get("/api/file-types")
async def file_types():
    return verticals.FILE_GROUPS


# ------------------------------------------------------------------ blacklist

class BlacklistIn(BaseModel):
    domain: str
    reason: str = ""


@app.get("/api/blacklist")
async def bl_list():
    return store.blacklist(current_user())


@app.post("/api/blacklist")
async def bl_add(item: BlacklistIn):
    d = item.domain.strip().lower()
    if "/" in d or "." not in d or len(d) > 253:
        raise HTTPException(400, "domain only, e.g. example.com")
    store.blacklist_add(d, item.reason, current_user())
    return {"ok": True}


@app.delete("/api/blacklist/{domain}")
async def bl_remove(domain: str):
    store.blacklist_remove(domain, current_user())
    return {"ok": True}


# ------------------------------------------------------------------ browser integration

@app.get("/suggest")
async def suggest(q: str = Query("", max_length=200)):
    # OpenSearch suggestions format: [query, [completions]]
    return JSONResponse([q, store.suggest(q, user=current_user())], media_type="application/x-suggestions+json")


@app.get("/api/me")
async def me(request: Request):
    user, role = CURRENT.get()
    # set by the front door from `tailscale whois` (shown in the UI to check which device/profile is connected)
    node = re.sub(r"[^\w.-]", "", request.headers.get("x-sharxearch-node", ""))[:63]
    return {"role": role, "vpn_locked": role == "guest", "vpn_setup": VPN_CONF.exists(), "own_history": True, "node": node, "version": VERSION}


@app.delete("/api/history")
async def clear_history():
    store.clear_history(current_user())
    return {"ok": True}


@app.get("/opensearch.xml")
async def opensearch(request: Request):
    base = str(request.base_url).rstrip("/")
    if is_proxied(request):           # plain http only on the optional tailnet-IP address (setup-tailscale -HttpPort)
        proto = "http" if request.headers.get("x-forwarded-proto", "").lower() == "http" else "https"
        base = f"{proto}://" + request.headers.get("host", "")
    xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<OpenSearchDescription xmlns="http://a9.com/-/spec/opensearch/1.1/">
  <ShortName>Sharxearch</ShortName>
  <Description>Private search</Description>
  <InputEncoding>UTF-8</InputEncoding>
  <Image height="16" width="16" type="image/x-icon">{base}/favicon.ico</Image>
  <Url type="text/html" template="{base}/search?q={{searchTerms}}"/>
  <Url type="application/x-suggestions+json" template="{base}/suggest?q={{searchTerms}}"/>
</OpenSearchDescription>"""
    return Response(xml, media_type="application/opensearchdescription+xml")


@app.get("/favicon.ico")
async def favicon():
    return FileResponse(STATIC / "favicon.ico", media_type="image/x-icon", headers={"Cache-Control": "max-age=86400"})


@app.get("/logo.png")
@app.get("/apple-touch-icon.png")
async def logo(request: Request):
    name = "apple-touch-icon.png" if request.url.path.startswith("/apple") else "logo.png"
    return FileResponse(STATIC / name, media_type="image/png", headers={"Cache-Control": "max-age=86400"})


@app.get("/")
@app.get("/search")
async def ui():
    return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-cache"})


@app.on_event("startup")
async def _prune_loop():
    async def loop():
        while True:
            await asyncio.sleep(3600)
            store.cache_prune(STALE_MAX)
            store.prune_seen(180 * 86400)
    asyncio.create_task(loop())


@app.on_event("startup")
async def _warm_searxng():
    """SearXNG's engines time out on the first query after a cold start (the VM starts cold on
    every wake), so send one throwaway query to each instance in the background."""
    async def warm(base: str):
        for _ in range(12):                      # containers may still be starting
            try:
                await http.get(f"{base}/search", params={"q": "weather", "format": "json"}, timeout=20)
                return
            except httpx.HTTPError:
                await asyncio.sleep(5)
    asyncio.create_task(warm(SEARX_DIRECT))
    if VPN_CONFIGURED():
        asyncio.create_task(warm(SEARX_VPN))
