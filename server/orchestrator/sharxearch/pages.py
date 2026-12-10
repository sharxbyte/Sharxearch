"""Skims result pages before they are listed: is the page alive, is it about the search, and if it is a
question, did anyone ever answer it?

Page text is kept in memory only, for a few minutes, so the short answer (answers.py) can quote it. It is
never written to disk or logged. VPN searches read pages through the VPN; sites that refuse automated
reading are left alone and judged by their search snippet."""
from __future__ import annotations

import asyncio
import ipaddress
import json
import re
import socket
import time
from dataclasses import dataclass, field
from http.cookiejar import CookieJar, DefaultCookiePolicy
from urllib.parse import unquote, urljoin, urlsplit

import httpx
from selectolax.lexbor import LexborHTMLParser

from . import net
from .heuristics import PARKED, _tokens
from .media import fetchable

MAX_BYTES = 1_500_000
MAX_TEXT = 60_000
PAGE_TIMEOUT = 4.5
MIN_TEXT = 300                                   # less than this isn't an article or a thread
KEEP = 900                                       # seconds a page stays in memory
KEEP_MAX = 400


@dataclass
class Page:
    state: str = "unread"                        # read | unread (refused, not text, too slow) | dead
    title: str = ""
    text: str = ""
    question: bool = False                       # a question or a thread that starts with one
    answers: int | None = None                   # replies to it; None when the page doesn't say
    words: set[str] = field(default_factory=set)


# ---------------------------------------------------------------------------- fetching

def _client(**kw) -> httpx.AsyncClient:
    # no cookies, ever: sites must not be able to link one search to the next
    return httpx.AsyncClient(timeout=PAGE_TIMEOUT, headers=net.HEADERS, follow_redirects=False,
                             cookies=CookieJar(DefaultCookiePolicy(allowed_domains=[])),
                             limits=httpx.Limits(max_connections=40, max_keepalive_connections=0), **kw)


_direct = _client()
_vpn = _client(proxy=net.VPN_PROXY)
_LOCAL = re.compile(r"(?:^|\.)(?:localhost|local|lan|home|internal|intranet|arpa|ts\.net)$", re.I)


async def allowed(url: str, vpn: bool) -> bool:
    """Public web addresses only. The VM shares the PC's network, so a result (or a redirect) must not be
    able to make the server read something on the PC, the LAN or the tailnet."""
    try:
        s = urlsplit(url)
        host, port = (s.hostname or "").rstrip("."), s.port
    except ValueError:
        return False
    if s.scheme not in ("http", "https") or not host or port not in (None, 80, 443) or _LOCAL.search(host):
        return False
    try:
        return ipaddress.ip_address(host).is_global
    except ValueError:
        pass
    if "." not in host or re.fullmatch(r"[\dx.a-f]+", host.lower()) and not re.search(r"\.[a-z]{2,}$", host.lower()):
        return False                             # odd spellings of an IP address
    if vpn:
        return True                              # the name is resolved inside the tunnel, where nothing local lives
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(host, port or 443, type=socket.SOCK_STREAM)
    except OSError:
        return False
    return bool(infos) and all(ipaddress.ip_address(i[4][0].split("%")[0]).is_global for i in infos)


async def _get(url: str, vpn: bool) -> tuple[int, str, bytes]:
    """(status, content type, body) after at most 4 redirects, each one checked."""
    c = _vpn if vpn else _direct
    for _ in range(5):
        if not await allowed(url, vpn):
            raise ValueError("address not allowed")
        async with c.stream("GET", url) as r:
            if not vpn and (stream := r.extensions.get("network_stream")) is not None:
                peer = stream.get_extra_info("server_addr")      # the name may resolve differently the second time
                if peer and not ipaddress.ip_address(peer[0].split("%")[0]).is_global:
                    raise ValueError("address not allowed")
            if r.is_redirect:
                url = urljoin(url, r.headers.get("location", ""))
                continue
            ctype = r.headers.get("content-type", "").split(";")[0].strip().lower()
            if r.status_code >= 400 or ctype not in ("text/html", "application/xhtml+xml", "text/plain", ""):
                return r.status_code, ctype, b""
            buf = bytearray()
            async for chunk in r.aiter_bytes():
                buf += chunk
                if len(buf) > MAX_BYTES:
                    break
            return r.status_code, ctype, bytes(buf)
    raise ValueError("too many redirects")


_SE_URL = re.compile(r"^https?://(?:www\.)?(stackoverflow|superuser|serverfault|askubuntu|mathoverflow|[a-z0-9-]+(?=\.stackexchange))"
                     r"\.(?:com|net|stackexchange\.com)/(?:questions|q)/(\d+)")


async def stack_exchange(urls: list[str], vpn: bool) -> dict[str, Page]:
    """Questions and their answers from Stack Exchange's public API (their pages sit behind a bot check).
    One request per site, whatever the number of questions."""
    sites: dict[str, dict[str, str]] = {}
    for u in urls:
        if m := _SE_URL.match(u):
            sites.setdefault("mathoverflow.net" if m[1] == "mathoverflow" else m[1], {})[m[2]] = u
    out: dict[str, Page] = {}

    async def one(site: str, ids: dict[str, str]):
        try:
            r = await (_vpn if vpn else _direct).get(
                f"https://api.stackexchange.com/2.3/questions/{';'.join(list(ids)[:20])}/answers",
                params={"site": site, "filter": "withbody", "sort": "votes", "pagesize": 60})
            data = r.json() if r.status_code == 200 else {}
        except (httpx.HTTPError, ValueError):
            return
        if "items" not in data:
            return
        for qid, u in ids.items():
            got = [a for a in data["items"] if str(a.get("question_id")) == qid]
            if not got and data.get("has_more"):
                continue
            html = "".join(f"<p>{a.get('body', '')}</p>" for a in got[:5])
            page = Page("read", "", _text(LexborHTMLParser(html)) if html else "", True, len(got))
            page.words = {stem(t) for t in _tokens(page.text)}
            out[u] = page
    await asyncio.gather(*(one(s, ids) for s, ids in sites.items()))
    return out


async def fetch(url: str, vpn: bool) -> Page:
    try:
        async with asyncio.timeout(PAGE_TIMEOUT):
            status, ctype, body = await _get(url, vpn)
            if status in (404, 410):
                return Page("dead")
            if status >= 400 or not body:
                return Page()
            page = await asyncio.to_thread(parse, body, ctype)
    except (httpx.HTTPError, httpx.InvalidURL, ValueError, TimeoutError, OSError):
        return Page()
    page.words = {stem(t) for t in _tokens(page.title + " " + page.text)}
    return page


_cache: dict[tuple[str, bool], tuple[float, Page]] = {}


async def fetch_all(urls: list[str], vpn: bool, budget: float) -> dict[str, Page]:
    """Read pages side by side; whatever isn't in within `budget` seconds counts as unread."""
    now = time.time()
    for k in [k for k, (t, _) in _cache.items() if now - t > KEEP]:
        del _cache[k]
    while len(_cache) > KEEP_MAX:
        del _cache[next(iter(_cache))]
    out = {u: _cache[(u, vpn)][1] for u in urls if (u, vpn) in _cache}
    per_host: dict[str, asyncio.Semaphore] = {}

    async def one(u: str):
        async with per_host.setdefault(urlsplit(u).netloc, asyncio.Semaphore(2)):
            out[u] = p = await fetch(u, vpn)
            if p.state != "unread":
                _cache[(u, vpn)] = (time.time(), p)

    async def se(us: list[str]):
        for u, p in (await stack_exchange(us, vpn)).items():
            out[u] = p
            _cache[(u, vpn)] = (time.time(), p)
    todo = [u for u in dict.fromkeys(urls) if u not in out and fetchable(u)]     # Wikimedia asks not to be read this way
    asked = [u for u in todo if _SE_URL.match(u)]
    tasks = [asyncio.create_task(one(u)) for u in todo if u not in asked]
    if asked:
        tasks.append(asyncio.create_task(se(asked)))
    if tasks:
        _, late = await asyncio.wait(tasks, timeout=budget)
        for t in late:
            t.cancel()
    return out


# ---------------------------------------------------------------------------- reading a page

_DROP = "script,style,noscript,svg,nav,footer,aside,iframe,template,form button,select,[aria-hidden=true],[hidden]"
_BLOCKS = {"p", "div", "li", "ul", "ol", "h1", "h2", "h3", "h4", "h5", "h6", "tr", "table", "section", "article", "main",
           "blockquote", "pre", "dd", "dt", "br", "hr", "header", "figcaption", "summary", "details", "form", "label"}
_WALL = re.compile(r"just a moment|attention required|access (?:to this page has been )?denied|are you (?:a )?(?:human|robot)|"
                   r"captcha|verif(?:ication|y (?:that )?you(?:'re| are))|security check|enable javascript|unusual traffic|pardon our", re.I)
_GONE = re.compile(r"\b(?:page (?:not|can(?:'|no)t be) found|404(?: error| not found)?$|^404\b|no longer (?:available|exists)|"
                   r"(?:thread|topic|post|question) (?:not found|has been (?:deleted|removed)))", re.I)
# one element per post in common forum software (XenForo, phpBB, vBulletin, Discourse, SMF, Invision)
_POSTS = ("article.message--post", "div.postbody", "li.postcontainer, li.postbitlegacy", "div.topic-post, div.crawler-post",
          "div.post_wrapper", "article.ipsComment, article.cPost")


def parse(body: bytes, ctype: str = "text/html") -> Page:
    if ctype == "text/plain":
        return Page("read", "", body.decode("utf-8", "replace")[:MAX_TEXT])
    tree = LexborHTMLParser(body)
    title = _squash(tree.css_first("title").text()) if tree.css_first("title") else ""
    question, answers = _structured(tree)
    if answers is None and (n := tree.css_first("[itemprop=answerCount], [data-answercount]")) is not None:
        question = True
        answers = _num(n.attributes.get("data-answercount") or n.attributes.get("content") or n.text())
    if answers is None:
        for sel in _POSTS:
            if (n := len(tree.css(sel))) > 0:
                question, answers = question or title.rstrip().endswith("?"), n - 1
                break
    hidden = "".join(n.html or "" for n in tree.css("noscript"))
    for n in tree.css(_DROP):
        n.decompose()
    text = _text(tree)
    if len(text) < MIN_TEXT and len(hidden) > 1000:      # Discourse keeps the readable page in <noscript>
        text = _text(LexborHTMLParser(re.sub(r"</?noscript[^>]*>", "", hidden)))
    if _GONE.search(title) or (len(text) < 1500 and PARKED.search(title + " " + text)):
        return Page("dead", title)
    if len(text) < MIN_TEXT or (_WALL.search(title) and len(text) < 3000):
        return Page("unread", title)             # a bot check, or a page that only works with JavaScript
    return Page("read", title, text, question, answers)


def _squash(s: str) -> str:
    return " ".join(s.split())


def _text(tree: LexborHTMLParser) -> str:
    parts: list[str] = []
    size = 0
    if tree.body is None:
        return ""
    for n in tree.body.traverse(include_text=True):
        if n.tag == "-text":
            t = n.text_content or ""
            parts.append(t.replace("\n", " "))
            size += len(t)
            if size > 4 * MAX_TEXT:
                break
        elif n.tag in _BLOCKS:
            parts.append("\n")
        elif n.tag in ("td", "th"):
            parts.append(" | ")
    lines = (_squash(x).strip("| ") for x in "".join(parts).split("\n"))
    return "\n".join(x for x in lines if x)[:MAX_TEXT]


def _num(v) -> int | None:
    m = re.search(r"\d+", str(v).replace(",", ""))
    return int(m.group(0)) if m else None


def _structured(tree: LexborHTMLParser) -> tuple[bool, int | None]:
    """(is a question, number of answers) from the page's own schema.org data. An FAQ page also lists
    "Question" items, so only a page that says it is a Q&A page or a forum post counts."""
    for s in tree.css('script[type="application/ld+json"]'):
        try:
            todo = [json.loads(s.text(strip=False))]
        except ValueError:
            continue
        for _ in range(300):
            if not todo:
                break
            x = todo.pop()
            if isinstance(x, list):
                todo += x
                continue
            if not isinstance(x, dict):
                continue
            kind = x.get("@type")
            kinds = kind if isinstance(kind, list) else [kind]
            if "QAPage" in kinds:
                m = x.get("mainEntity")
                m = m[0] if isinstance(m, list) and m else m
                if isinstance(m, dict):
                    given = [a for k in ("acceptedAnswer", "suggestedAnswer") if (a := m.get(k))]
                    listed = sum(len(a) if isinstance(a, list) else 1 for a in given)
                    n = _num(m["answerCount"]) if m.get("answerCount") is not None else None
                    return True, max(n or 0, listed) if given or n is not None else None
            if "DiscussionForumPosting" in kinds:
                n = x.get("commentCount")
                if n is None and isinstance(c := x.get("comment"), list):
                    n = len(c)
                asks = str(x.get("headline") or x.get("name") or "").rstrip().endswith("?")
                return asks, _num(n) if n is not None else None
            todo += [x[k] for k in ("@graph", "mainEntity") if k in x]
    return False, None


# ---------------------------------------------------------------------------- is it about the search?

def stem(t: str) -> str:
    """Just enough to let "searches" match "searching" ("search")."""
    for end in ("ies", "ing", "ed", "es", "s", "ly"):
        if t.endswith(end) and len(t) - len(end) >= 3:
            t = t[:-len(end)] + ("y" if end == "ies" else "")
            break
    return t[:-1] if len(t) > 3 and t.endswith("e") else t


def coverage(terms: list[str], r: dict, page: Page) -> float:
    """Share of the words that matter found anywhere on the page, its title, snippet or address."""
    if not terms:
        return 1.0
    have = page.words | {stem(t) for t in _tokens(" ".join((r.get("title", ""), r.get("snippet", ""), unquote(r["url"]))))}
    glued = re.sub(r"[^a-z0-9]", "", r["url"].lower())

    def found(t: str) -> bool:                   # "invented" also matches "inventor" and "invention"
        s = stem(t)
        return s in have or (len(t) > 3 and t in glued) or (len(s) >= 5 and any(w.startswith(s) for w in have))
    return sum(map(found, terms)) / len(terms)


_SE_SNIPPET = re.compile(r"// score: -?\d+")     # how SearXNG's Stack Exchange engines describe a question
_NO_REPLIES = re.compile(r"\b(?:0|no|zero) (?:comments?|answers?|replies|responses)\b", re.I)


def unanswered(r: dict, page: Page | None) -> bool:
    """Someone asked, and nobody answered, going by counts (the page's own, or the engine's snippet)."""
    snippet = r.get("snippet", "")
    community = r.get("kind") in ("reddit", "stackexchange", "forum")
    if page and page.state == "read" and page.answers is not None:
        return page.answers == 0 and (page.question or community)
    if r.get("kind") == "stackexchange" and _SE_SNIPPET.search(snippet):
        return "is answered" not in snippet
    return community and bool(_NO_REPLIES.search(snippet))


# ---------------------------------------------------------------------------- the parts of a page worth reading

def passages(text: str, terms: list[str], limit: int, size: int = 320) -> str:
    """The parts of the page that match the query best, in page order, up to `limit` characters."""
    chunks: list[str] = []
    cur = ""
    for piece in re.split(r"\n|(?<=[.!?])\s+(?=[A-Z0-9\"“(])", text):
        if cur and len(cur) + len(piece) > size:
            chunks.append(cur)
            cur = ""
        cur = f"{cur} {piece}".strip()
        while len(cur) > 2 * size:
            chunks.append(cur[:size])
            cur = cur[size:]
    if cur:
        chunks.append(cur)
    want = {stem(t) for t in terms}

    def score(i: int) -> float:
        toks = [stem(t) for t in _tokens(chunks[i])]
        hits = want & set(toks)
        s = len(hits) + 0.15 * min(6, sum(t in want for t in toks)) - 0.01 * min(i, 60)
        return s + (0.3 if hits and re.search(r"\d", chunks[i]) else 0) - (1 if len(toks) < 5 else 0)
    picked, used = [], 0
    for i in sorted(range(len(chunks)), key=score, reverse=True):
        if used + len(chunks[i]) > limit:
            if used:
                break
            chunks[i] = chunks[i][:limit]
        picked.append(i)
        used += len(chunks[i])
    return " … ".join(chunks[i] for i in sorted(picked))
