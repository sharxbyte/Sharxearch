"""Source classification (expert / news / reference / community / forum) and news-intent detection.

Ranking policy (see app.rank):
  * relevance to the query always comes first; nothing is included just because of its source
  * expert sites and established news outlets get a boost
  * community sources (Reddit, Stack Exchange, forums) and Wikipedia are actively *searched for*
    with side queries, but only kept if they're relevant, and capped so they can't flood the page
  * for news-like queries, recency dominates: last day > last week > last month > older
"""
from __future__ import annotations

import datetime as dt
import re
from urllib.parse import urlsplit

# ---------------------------------------------------------------------------- domain lists
# Suffix match: "nih.gov" also matches "www.ncbi.nlm.nih.gov".

NEWS = {
    "apnews.com", "reuters.com", "bbc.com", "bbc.co.uk", "npr.org", "pbs.org", "theguardian.com",
    "nytimes.com", "washingtonpost.com", "wsj.com", "bloomberg.com", "ft.com", "economist.com",
    "aljazeera.com", "cnn.com", "nbcnews.com", "abcnews.go.com", "cbsnews.com", "axios.com",
    "politico.com", "thehill.com", "usatoday.com", "latimes.com", "theatlantic.com", "newyorker.com",
    "propublica.org", "csmonitor.com", "time.com", "newsweek.com", "foxnews.com", "cnbc.com",
    "marketwatch.com", "forbes.com", "businessinsider.com", "fortune.com", "dw.com", "france24.com",
    "lemonde.fr", "spiegel.de", "japantimes.co.jp", "scmp.com", "cbc.ca", "globalnews.ca", "abc.net.au",
    "arstechnica.com", "theverge.com", "techcrunch.com", "wired.com", "engadget.com", "zdnet.com",
    "theregister.com", "404media.co", "semafor.com", "vox.com", "theintercept.com", "statnews.com",
    "espn.com", "theathletic.com", "variety.com", "hollywoodreporter.com", "opb.org", "oregonlive.com",
}

EXPERT = {
    # standards, official docs, developer references
    "w3.org", "ietf.org", "rfc-editor.org", "iso.org", "ieee.org", "unicode.org", "whatwg.org",
    "developer.mozilla.org", "docs.python.org", "python.org", "learn.microsoft.com", "docs.microsoft.com",
    "developer.apple.com", "developer.android.com", "kernel.org", "docs.kernel.org", "man7.org",
    "rust-lang.org", "go.dev", "nodejs.org", "postgresql.org", "sqlite.org", "nginx.org", "apache.org",
    "debian.org", "ubuntu.com", "archlinux.org", "wiki.archlinux.org", "freebsd.org", "docker.com",
    "kubernetes.io", "git-scm.com", "tailscale.com", "wireguard.com", "cloudflare.com", "owasp.org",
    "nist.gov", "cisa.gov", "cve.org",
    # science, medicine, research
    "who.int", "cdc.gov", "nih.gov", "fda.gov", "mayoclinic.org", "clevelandclinic.org", "hopkinsmedicine.org",
    "medlineplus.gov", "cochranelibrary.com", "thelancet.com", "nejm.org", "bmj.com", "jamanetwork.com",
    "nature.com", "science.org", "cell.com", "pnas.org", "arxiv.org", "plos.org", "springer.com",
    "sciencedirect.com", "nasa.gov", "noaa.gov", "usgs.gov", "epa.gov", "britannica.com",
    "si.edu", "khanacademy.org", "investopedia.com", "consumerreports.org", "nolo.com", "irs.gov",
    "ssa.gov", "sec.gov", "federalreserve.gov", "bls.gov", "census.gov", "energy.gov",
}
EXPERT_TLDS = (".gov", ".edu", ".mil", ".int", ".gov.uk", ".ac.uk", ".gc.ca", ".gov.au", ".edu.au")
EXPERT_PREFIXES = ("docs.", "developer.", "developers.", "devdocs.", "learn.", "support.", "help.")

REFERENCE = {"wikipedia.org", "wikivoyage.org", "wikidata.org"}

# Dictionaries are reliable, but a definition of one word of a query rarely answers the query: they are
# only ranked when the searcher asks for a definition or the page matches the whole query (see app.rank).
DICTIONARY = {
    "wiktionary.org", "merriam-webster.com", "dictionary.com", "thesaurus.com", "collinsdictionary.com",
    "thefreedictionary.com", "vocabulary.com", "oxfordlearnersdictionaries.com", "oed.com", "lexico.com",
    "yourdictionary.com", "urbandictionary.com", "wordreference.com", "macmillandictionary.com",
    "ldoceonline.com", "wordnik.com", "wordhippo.com", "etymonline.com", "ahdictionary.com", "definitions.net",
    "synonym.com", "powerthesaurus.org", "learnersdictionary.com", "dictionary.reverso.net", "howjsay.com",
    "youglish.com", "rhymezone.com", "onelook.com", "dictionary.cambridge.org", "word.tips", "wordsmyth.net",
}
DICTIONARY_PATH = re.compile(r"^/(?:[a-z]{2}(?:-[a-z]{2})?/)?(?:dictionary|definition|define|meaning|thesaurus)(?:/|$)",
                             re.I)

COMMUNITY = {   # big general Q&A / discussion sites
    "reddit.com": "reddit",
    "stackoverflow.com": "stackexchange", "stackexchange.com": "stackexchange", "superuser.com": "stackexchange",
    "serverfault.com": "stackexchange", "askubuntu.com": "stackexchange", "mathoverflow.net": "stackexchange",
    "news.ycombinator.com": "forum", "lobste.rs": "forum", "lemmy.world": "forum", "discourse.org": "forum",
}

FORUM_PATH = re.compile(
    r"(/forums?/|/threads?/|/topic/|/t/[^/]+/\d+|viewtopic\.php|showthread\.php|/community/|/discussions?/"
    r"|/boards?/|/questions/\d+|/comments/|/answers/)", re.I)
FORUM_HOST = re.compile(r"^(forums?|community|discuss|discourse|boards?|answers)\.", re.I)


def _suffix_in(domain: str, names: set[str] | dict) -> str | None:
    parts = domain.split(".")
    for i in range(len(parts) - 1):
        cand = ".".join(parts[i:])
        if cand in names:
            return cand
    return None


def classify(url: str, domain: str) -> str:
    """One of: dictionary, expert, news, reference, reddit, stackexchange, forum, web."""
    if _suffix_in(domain, DICTIONARY) or DICTIONARY_PATH.match(urlsplit(url).path):
        return "dictionary"
    if _suffix_in(domain, REFERENCE):
        return "reference"
    hit = _suffix_in(domain, COMMUNITY)
    if hit:
        return COMMUNITY[hit]
    if FORUM_HOST.match(domain):                  # discuss.python.org is people talking, not python.org
        return "forum"
    if _suffix_in(domain, NEWS):
        return "news"
    if _suffix_in(domain, EXPERT) or domain.endswith(EXPERT_TLDS) or domain.startswith(EXPERT_PREFIXES):
        return "expert"
    path = urlsplit(url).path
    if FORUM_PATH.search(path):
        return "forum"
    return "web"


COMMUNITY_KINDS = {"reddit", "stackexchange", "forum"}

# ---------------------------------------------------------------------------- news intent

_NEWS_WORDS = re.compile(
    r"\b(news|latest|today|tonight|yesterday|this (?:week|month|morning|weekend)|breaking|update[sd]?|"
    r"announce[sd]?|announcement|live|election|polls?|primary|earnings|stocks?|share price|price of|"
    r"outage|is .{1,40} down|recall(?:ed)?|lawsuit|sued|verdict|ruling|indicted|arrested|resign(?:s|ed)?|"
    r"died|dies|death of|killed|shooting|crash|wildfire|fire|hurricane|storm|earthquake|flood|tornado|"
    r"ceasefire|war|strike|protest|layoffs?|acquisition|acquires|merger|ipo|launch(?:es|ed)?|released?|"
    r"release date|score|scores|standings|trade|injury|schedule|weather|forecast)\b", re.I)


def news_intent(q: str, now: dt.date | None = None) -> bool:
    now = now or dt.date.today()
    if _NEWS_WORDS.search(q):
        return True
    years = {str(now.year), str(now.year - 1)}
    return any(y in q for y in years)


# ---------------------------------------------------------------------------- dates

def age_hours(published: str | None) -> float | None:
    if not published:
        return None
    try:
        d = dt.datetime.fromisoformat(published.replace("Z", "+00:00"))
    except ValueError:
        return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=dt.timezone.utc)
    h = (dt.datetime.now(dt.timezone.utc) - d).total_seconds() / 3600
    return h if h >= -24 else None          # ignore nonsense future dates


def age_label(h: float | None) -> str:
    if h is None:
        return ""
    if h < 1:
        return "just now"
    if h < 24:
        return f"{int(h)}h ago"
    if h < 24 * 31:
        return f"{int(h // 24)}d ago"
    if h < 24 * 365:
        return f"{int(h // (24 * 30))}mo ago"
    return f"{int(h // (24 * 365))}y ago"
