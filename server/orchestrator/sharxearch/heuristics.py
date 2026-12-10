"""Stage-1 spam heuristics (fast, no model), plain-English query parsing and term-similarity scoring."""
from __future__ import annotations

import math
import re
from collections import Counter

SPAM_TLDS = {"xyz", "top", "click", "loan", "work", "gq", "cf", "tk", "ml", "buzz", "rest", "icu"}
SPAM_TITLE = re.compile(
    r"(\b(best|top)\s+\d+\b.*\b(20\d\d)\b)|(\bfree download\b)|(\b(crack|keygen|serial key)\b)|"
    r"(\bultimate guide\b.*\b20\d\d\b)|(\bin 20\d\d\b.*\b(reviewed|ranked)\b)|(\bcasino\b)|(\bnear me\b.*\bnear me\b)",
    re.I)
PARKED = re.compile(r"\b(domain (is )?for sale|buy this domain|parked free|this domain may be for sale)\b", re.I)


def _tokens(text: str) -> list[str]:
    return [t for t in re.findall(r"[a-z0-9]+", text.lower()) if len(t) > 1]


def spam_score(r: dict) -> float:
    """0 = clean, >= 1 = drop."""
    title, snippet, domain = r.get("title", ""), r.get("snippet", ""), r.get("domain", "")
    score = 0.0
    if domain.rsplit(".", 1)[-1] in SPAM_TLDS:
        score += 0.4
    if domain.count("-") >= 3 or sum(c.isdigit() for c in domain) >= 5:
        score += 0.3
    if SPAM_TITLE.search(title):
        score += 0.4
    if PARKED.search(title + " " + snippet):
        score += 1.0
    toks = _tokens(title + " " + snippet)
    if len(toks) >= 12:
        counts = Counter(toks)
        rep = counts.most_common(1)[0][1] / len(toks)
        if rep > 0.18:                                   # keyword stuffing
            score += 0.4
        entropy = -sum(c / len(toks) * math.log2(c / len(toks)) for c in counts.values())
        if entropy < 2.5:
            score += 0.3
    return score


# ---------------------------------------------------------------------------- plain-English queries
# "is there a free CNC program for mac" should be searched and ranked on "free CNC program mac": the words
# that only phrase the question ("is", "there", "a", "for") must not pull in pages that match just them
# (a dictionary entry for "there", there.com, ...).

STOPWORDS = frozenset("""
a an the and or but nor if then than so of to in on at by for with without from into onto about over under
between through during before after above below up down out off as is are was were be been being am do does
did doing done have has had having i me my mine myself we us our ours you your yours he him his she her hers
it its itself they them their theirs this that these those there here what which who whom whose when where why
how can could should would will shall may might must not no any some all each every either neither both few
more much many such own same too very just also only even still yet ever really actually please tell show
give let anyone someone somebody anybody something anything thing things way ways possible know need want
wanna gonna im ive id dont doesnt isnt arent cant wont didnt i
""".split())

QUESTION = re.compile(
    r"^\s*(?:is|are|was|were|do|does|did|can|could|should|would|will|has|have|how|what|what's|whats|why|"
    r"where|when|who|which|any|anyone|i need|i want|i'm looking|im looking|looking for|help me|tell me|"
    r"show me|find me|is there|are there)\b|\?\s*$", re.I)

DEFINITION = re.compile(
    r"\b(?:define|definitions?|meanings?|what (?:does|do|did) .{1,60} mean|means|meant|synonyms?|antonyms?|"
    r"pronounc\w*|etymology|origin of the word|spell(?:ing|ed)?|dictionary|thesaurus|translat\w*|"
    r"word for|in a sentence|rhymes? with|slang)\b", re.I)


def is_question(q: str) -> bool:
    return bool(QUESTION.search(q))


def definition_intent(q: str) -> bool:
    """Only these queries want dictionary pages first; otherwise a definition rarely answers the whole query."""
    return bool(DEFINITION.search(q))


def content_terms(q: str) -> list[str]:
    """The words a result has to be about: the query's tokens without the ones that only phrase it.
    A query that isn't a question and is mostly such words is a name or title ("There Will Be Blood",
    "The Who"): then every word counts."""
    toks = list(dict.fromkeys(_tokens(q)))
    content = [t for t in toks if t not in STOPWORDS]
    if not content or (not is_question(q) and 2 * len(content) < len(toks)):
        return toks
    return content


def keyword_query(q: str) -> str:
    """A plain-English question as a keyword search: "is there a free CNC program for mac?" ->
    "free CNC program mac". Quoted phrases and words like C++ or .NET are kept as written."""
    out: list[str] = []
    for m in re.finditer(r'"[^"]+"|\S+', q):
        w = m.group(0)
        if w.startswith('"'):
            out.append(w)
            continue
        w = w.strip("?!,.;:()[]{}'\u2018\u2019\u201c\u201d") if not w.lower().startswith(".") else w.rstrip("?!,;:")
        if w and re.sub(r"[^a-z0-9]", "", w.lower()) not in STOPWORDS:
            out.append(w)
    return " ".join(out) or q.strip()


def coverage(terms: list[str], r: dict) -> float:
    """Share of the query's content words found in a result's title, snippet or address."""
    if not terms:
        return 0.0
    have = set(_tokens(r.get("title", "") + " " + r.get("snippet", "") + " " + r.get("url", "")))
    return sum(t in have for t in terms) / len(terms)


def similarity(q: str, r: dict, variants: list[str] = (), terms: list[str] | None = None) -> float:
    """Term-overlap similarity of a result to the query (and, at lower weight, its expansions).
    `terms` are the words that count (default: the query's content words, see content_terms)."""
    qt = set(terms if terms is not None else content_terms(q))
    if not qt:
        return 0.0
    title, body, url = set(_tokens(r.get("title", ""))), set(_tokens(r.get("snippet", ""))), set(_tokens(r.get("url", "")))
    s = 3 * len(qt & title) + 1.5 * len(qt & body) + 1 * len(qt & url)
    s /= 5.5 * len(qt)
    if q.lower() in (r.get("title", "") + " " + r.get("snippet", "")).lower():
        s += 0.5                                         # exact phrase
    for v in variants:
        vt = set(_tokens(v)) - qt
        if vt:
            s += 0.15 * len(vt & (title | body)) / len(vt)
    return s
