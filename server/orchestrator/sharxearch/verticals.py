"""Query plans for the non-default tabs (files, research, shopping side queries) and a pacer that
keeps them from getting the search engines rate-limited.

Pacing: each planned query is sent to ONE engine (round-robin over engines that understand
site:/filetype:), and each engine gets at most one request every ENGINE_GAP seconds, process-wide.
Searches with many queries are therefore slower, but no single engine sees a burst."""
from __future__ import annotations

import asyncio
import re
import time
from urllib.parse import urlsplit

ROTATION = ["bing", "brave", "startpage", "yahoo", "duckduckgo"]
ENGINE_GAP = 2.0


class Pacer:
    def __init__(self, gap: float = ENGINE_GAP):
        self.gap = gap
        self.next_free: dict[str, float] = {}
        self.lock = asyncio.Lock()

    async def wait(self, engine: str) -> None:
        async with self.lock:
            now = time.monotonic()
            at = max(now, self.next_free.get(engine, 0))
            self.next_free[engine] = at + self.gap
        if at > now:
            await asyncio.sleep(at - now)


pacer = Pacer()


async def run_paced(plan: list[tuple], search, start: int = 0) -> list[list[dict] | None]:
    """plan: (query, via, categories) tuples. `search(q, via, categories, engine)` -> list|None.
    Retries an empty answer once on the next engine (one engine may be CAPTCHA-ing us)."""
    async def one(i: int, item: tuple):
        q, via, cats = item
        res = None
        for k in range(2):
            eng = ROTATION[(start + i + k) % len(ROTATION)]
            await pacer.wait(eng)
            res = await search(q, via, cats, eng)
            if res:
                return res
        return res
    return await asyncio.gather(*(one(i, it) for i, it in enumerate(plan)))


# ------------------------------------------------------------------ files

FILE_GROUPS = {
    "pdf": ["pdf"], "documents": ["doc", "docx", "odt", "rtf"], "spreadsheets": ["xls", "xlsx", "ods", "csv"],
    "slides": ["ppt", "pptx", "odp"], "ebooks": ["epub", "mobi", "azw3", "djvu"],
    "archives": ["zip", "7z", "rar"], "disk images": ["iso", "img"],
    "software": ["exe", "msi", "dmg", "apk", "appimage", "deb"], "audio": ["mp3", "flac", "ogg", "wav", "m4a"],
    "video": ["mp4", "mkv", "webm"], "3d models": ["stl", "3mf", "obj", "step"], "cad": ["dwg", "dxf"],
    "graphics": ["svg", "psd", "ai", "tif"], "data": ["json", "xml", "sql", "parquet"], "text": ["txt", "md"],
}
ALL_EXTS = {e for v in FILE_GROUPS.values() for e in v}
EXT_RE = re.compile(r"^[a-z0-9]{1,9}$")

FILE_HOSTS = ["archive.org", "github.com", "sourceforge.net", "gitlab.com", "drive.google.com", "dropbox.com",
              "mediafire.com", "mega.nz", "zenodo.org", "codeberg.org"]
HOSTS_FOR = {
    "3d models": ["thingiverse.com", "printables.com", "cults3d.com", "grabcad.com"],
    "cad": ["grabcad.com", "cadforum.cz"],
    "pdf": ["scribd.com", "osf.io", "semanticscholar.org"],
    "documents": ["scribd.com"],
    "data": ["kaggle.com", "data.gov", "figshare.com", "huggingface.co"],
    "spreadsheets": ["data.gov", "kaggle.com"],
    "software": ["f-droid.org", "apkmirror.com"],
    "audio": ["freesound.org"],
}
ALL_HOSTS = set(FILE_HOSTS) | {h for v in HOSTS_FOR.values() for h in v}


def parse_exts(ft: str) -> tuple[list[str], str | None]:
    """'pdf' | 'ebooks' | 'stl,3mf' | '' -> (extensions, group)."""
    ft = ft.strip().lower()
    if ft in FILE_GROUPS:
        return FILE_GROUPS[ft], ft
    exts = [e.lstrip(".") for e in re.split(r"[,\s]+", ft) if e]
    exts = [e for e in exts if EXT_RE.match(e)][:6]
    group = next((g for g, v in FILE_GROUPS.items() if exts and exts[0] in v), None)
    return exts, group


def file_plan(q: str, exts: list[str], group: str | None) -> list[tuple]:
    plan = []
    for e in exts[:3]:                                        # direct file links
        plan.append((f"{q} filetype:{e}", "filetype", None))
    ext_words = " OR ".join(exts[:3])
    if exts:
        plan.append((f'intitle:"index of" {q} {exts[0]}', "opendir", None))   # open directory listings
    hosts = HOSTS_FOR.get(group or "", []) + FILE_HOSTS
    for h in dict.fromkeys(hosts):
        plan.append((f"{q} {ext_words} site:{h}".replace("  ", " "), "host", None))
    return plan


def file_kind(url: str, title: str, domain: str, exts: list[str]) -> str:
    path = urlsplit(url).path.lower()
    wanted = exts or ALL_EXTS
    if any(path.endswith("." + e) for e in wanted):
        return "file"
    if title.lower().startswith("index of"):
        return "opendir"
    if any(domain == h or domain.endswith("." + h) for h in ALL_HOSTS):
        return "host"
    return "web"


def direct_link(url: str) -> str | None:
    """Raw-file URL for hosts whose result links point at a viewer page."""
    s = urlsplit(url)
    host = (s.hostname or "").lower()
    if host in ("github.com", "www.github.com", "codeberg.org") and "/blob/" in s.path:
        return url.replace("/blob/", "/raw/", 1).split("?")[0]
    if host == "gitlab.com" and "/-/blob/" in s.path:
        return url.replace("/-/blob/", "/-/raw/", 1).split("?")[0]
    if host.endswith("dropbox.com") and "dl=0" in url:
        return url.replace("dl=0", "dl=1")
    return None


FILE_BOOST ={"file": 0.6, "opendir": 0.35, "host": 0.3, "web": 0.0}


# ------------------------------------------------------------------ research (papers, patents, books, health)

ISBN = re.compile(r"\b(?:97[89][- ]?)?\d{1,5}[- ]?\d{1,7}[- ]?\d{1,7}[- ]?[\dX]\b")
PAPER = {"arxiv.org", "doi.org", "pubmed.ncbi.nlm.nih.gov", "ncbi.nlm.nih.gov", "europepmc.org", "semanticscholar.org",
         "scholar.google.com", "researchgate.net", "sciencedirect.com", "springer.com", "link.springer.com",
         "nature.com", "wiley.com", "tandfonline.com", "jstor.org", "plos.org", "biorxiv.org", "medrxiv.org",
         "ssrn.com", "mdpi.com", "frontiersin.org", "ieeexplore.ieee.org", "dl.acm.org", "openalex.org",
         "academic.oup.com", "cell.com", "thelancet.com", "nejm.org", "jamanetwork.com", "bmj.com", "pnas.org",
         "science.org", "sagepub.com", "zenodo.org", "osf.io", "core.ac.uk", "hal.science", "openreview.net",
         "aclanthology.org", "cochranelibrary.com"}
PATENT = {"patents.google.com", "uspto.gov", "ppubs.uspto.gov", "worldwide.espacenet.com", "patentscope.wipo.int",
          "freepatentsonline.com", "lens.org"}
BOOK = {"openlibrary.org", "books.google.com", "worldcat.org", "isbndb.com", "goodreads.com", "archive.org",
        "gutenberg.org", "hathitrust.org", "loc.gov"}
HEALTH = {"nih.gov", "cdc.gov", "who.int", "fda.gov", "hhs.gov", "health.gov", "nhs.uk", "medlineplus.gov",
          "mayoclinic.org", "clevelandclinic.org", "ema.europa.eu", "cancer.gov", "clinicaltrials.gov"}
RESEARCH_BOOST = {"paper": 0.4, "patent": 0.35, "health": 0.35, "book": 0.3, "reference": 0.25, "web": 0.0}


def _in(domain: str, names: set[str]) -> bool:
    parts = domain.split(".")
    return any(".".join(parts[i:]) in names for i in range(len(parts) - 1))


def research_kind(url: str, domain: str, template: str | None) -> str:
    if _in(domain, PATENT):
        return "patent"
    if domain.endswith("wikipedia.org"):
        return "reference"
    if template == "paper.html" or _in(domain, PAPER):
        return "paper"
    if _in(domain, HEALTH):
        return "health"
    if _in(domain, BOOK):
        return "book"
    return "web"


def research_plan(q: str) -> tuple[list[tuple], list[tuple]]:
    """(direct, paced): category searches go straight to SearXNG's scholarly engines (each has
    its own API), site: queries are paced across the general web engines."""
    direct = [(q, "papers", "science"), (q, "books", "books"), (q, "wiki", "wikimedia")]
    paced = [(f"{q} site:researchgate.net", "researchgate", None),
             (f"{q} site:patents.google.com", "patents", None),
             (f"{q} (site:nih.gov OR site:cdc.gov OR site:who.int OR site:nhs.uk)", "health", None),
             (f"{q} site:books.google.com OR site:openlibrary.org", "books-web", None)]
    if ISBN.search(q):
        paced.insert(0, (f"ISBN {ISBN.search(q).group(0)}", "isbn", None))
    return direct, paced
