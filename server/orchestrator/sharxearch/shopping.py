"""Shopping vertical: local Craigslist listings, eBay (official Browse API when keys are configured,
otherwise eBay item pages found by web search), other stores and niche vendors via metasearch,
plus price / shipping / minimum-order extraction and a rough sales-tax estimate.

Location is only ever what the user typed (zip code or city) - never device location."""
from __future__ import annotations

import base64
import os
import re
import time
from urllib.parse import quote_plus, urlencode

import httpx
from selectolax.lexbor import LexborHTMLParser as HTMLParser

from . import net

# ------------------------------------------------------------------ text extraction

_NUM = r"(\d{1,3}(?:,\d{3})+(?:\.\d{1,2})?|\d+(?:\.\d{1,2})?)"
PRICE = re.compile(r"(?:US\s?|USD\s?)?\$\s?" + _NUM + r"(?:\s*(?:-|to|–)\s*(?:US\s?)?\$\s?" + _NUM + ")?", re.I)
FREE_SHIP = re.compile(r"\bfree (?:standard )?(?:shipping|delivery|postage)\b", re.I)
SHIP = re.compile(r"\+?\s*\$\s?" + _NUM + r"\s*(?:shipping|delivery|postage|s&h)\b", re.I)
MOQ = re.compile(r"(?:min(?:imum)?\.?\s*order(?:\s*quantity)?|\bMOQ)\s*[:\-]?\s*(\d[\d,]*)\s*([a-z]+)?", re.I)


def _f(s: str) -> float:
    return float(s.replace(",", ""))


def extract(text: str) -> dict:
    """Best-effort price info from a listing title/snippet."""
    out: dict = {}
    m = PRICE.search(text)
    if m:
        out["price"] = _f(m.group(1))
        if m.group(2):
            out["price_max"] = _f(m.group(2))
    if FREE_SHIP.search(text):
        out["shipping"] = 0.0
    elif (s := SHIP.search(text)):
        out["shipping"] = _f(s.group(1))
    if (q := MOQ.search(text)):
        unit = (q.group(2) or "").lower()
        out["moq"] = f"{q.group(1)} {unit}".strip() if unit not in ("", "of", "for", "and", "per") else q.group(1)
    return out


# ------------------------------------------------------------------ sales tax (rough)
# 3-digit zip prefix ranges -> state, and average combined state+local rates (Tax Foundation, 2024).

_ZIP3 = [(5, 5, "NY"), (6, 9, "PR"), (10, 27, "MA"), (28, 29, "RI"), (30, 38, "NH"), (39, 49, "ME"),
         (50, 54, "VT"), (55, 55, "MA"), (56, 59, "VT"), (60, 69, "CT"), (70, 89, "NJ"), (100, 149, "NY"),
         (150, 196, "PA"), (197, 199, "DE"), (200, 200, "DC"), (201, 201, "VA"), (202, 205, "DC"),
         (206, 219, "MD"), (220, 246, "VA"), (247, 268, "WV"), (270, 289, "NC"), (290, 299, "SC"),
         (300, 319, "GA"), (320, 349, "FL"), (350, 369, "AL"), (370, 385, "TN"), (386, 397, "MS"),
         (398, 399, "GA"), (400, 427, "KY"), (430, 459, "OH"), (460, 479, "IN"), (480, 499, "MI"),
         (500, 528, "IA"), (530, 549, "WI"), (550, 567, "MN"), (569, 569, "DC"), (570, 577, "SD"),
         (580, 588, "ND"), (590, 599, "MT"), (600, 629, "IL"), (630, 658, "MO"), (660, 679, "KS"),
         (680, 693, "NE"), (700, 714, "LA"), (716, 729, "AR"), (730, 749, "OK"), (750, 799, "TX"),
         (800, 816, "CO"), (820, 831, "WY"), (832, 838, "ID"), (840, 847, "UT"), (850, 865, "AZ"),
         (870, 884, "NM"), (885, 885, "TX"), (889, 898, "NV"), (900, 961, "CA"), (967, 968, "HI"),
         (970, 979, "OR"), (980, 994, "WA"), (995, 999, "AK")]
TAX = {"AL": 9.29, "AK": 1.82, "AZ": 8.38, "AR": 9.45, "CA": 8.85, "CO": 7.81, "CT": 6.35, "DE": 0, "DC": 6.0,
       "FL": 7.0, "GA": 7.38, "HI": 4.5, "ID": 6.03, "IL": 8.86, "IN": 7.0, "IA": 6.94, "KS": 8.65, "KY": 6.0,
       "LA": 9.56, "ME": 5.5, "MD": 6.0, "MA": 6.25, "MI": 6.0, "MN": 8.04, "MS": 7.06, "MO": 8.39, "MT": 0,
       "NE": 6.97, "NV": 8.24, "NH": 0, "NJ": 6.6, "NM": 7.62, "NY": 8.53, "NC": 7.0, "ND": 6.96, "OH": 7.24,
       "OK": 8.99, "OR": 0, "PA": 6.34, "RI": 7.0, "SC": 7.5, "SD": 6.11, "TN": 9.55, "TX": 8.2, "UT": 7.25,
       "VT": 6.36, "VA": 5.77, "WA": 9.38, "WV": 6.55, "WI": 5.7, "WY": 5.44, "PR": 11.5}
ZIP_RE = re.compile(r"^\s*(\d{5})(?:-\d{4})?\s*$")


def state_for_zip(z: str) -> str | None:
    p = int(z[:3])
    return next((s for lo, hi, s in _ZIP3 if lo <= p <= hi), None)


PRIVATE = {"craigslist", "marketplace", "forum"}   # person-to-person: usually no sales tax collected


def estimate(item: dict, state: str | None) -> None:
    """Adds est_tax / est_total in place (only when there's a price)."""
    price = item.get("price")
    if price is None:
        return
    ship = item.get("shipping")
    if state and state in TAX and item.get("shop") not in PRIVATE:
        item["est_tax"] = round((price + (ship or 0)) * TAX[state] / 100, 2)
        item["tax_note"] = f"~{TAX[state]:g}% avg {state} rate"
    elif item.get("shop") in PRIVATE:
        item["tax_note"] = "private sale - usually no sales tax"
    item["est_total"] = round(price + (ship or 0) + item.get("est_tax", 0), 2)


# ------------------------------------------------------------------ Craigslist

_areas: tuple[float, list] | None = None


async def _cl_areas(vpn: bool) -> list:
    global _areas
    if _areas and time.time() - _areas[0] < 7 * 86400:
        return _areas[1]
    r = await net.client(vpn).get("https://reference.craigslist.org/Areas")
    r.raise_for_status()
    _areas = (time.time(), r.json())
    return _areas[1]


async def resolve_location(loc: str, vpn: bool) -> dict | None:
    """{'kind': 'zip'|'area', 'zip'/'host', 'state', 'label'} for a typed zip code or city."""
    loc = loc.strip()
    if not loc:
        return None
    if (m := ZIP_RE.match(loc)):
        return {"kind": "zip", "zip": m.group(1), "state": state_for_zip(m.group(1)), "label": m.group(1)}
    city, _, st = (p.strip().lower() for p in loc.partition(","))
    st = st.upper()[:2]
    best, best_score = None, 0
    for a in await _cl_areas(vpn):
        names ={a.get("Hostname", "").lower(), a.get("Description", "").lower(), a.get("ShortDescription", "").lower()}
        names |= {s.get("Description", "").lower() for s in a.get("SubAreas", [])}
        names |= {s.get("ShortDescription", "").lower() for s in a.get("SubAreas", [])}
        score = 3 if city in names else 2 if any(n.startswith(city) for n in names if n) else \
            1 if any(city in n for n in names if n) else 0
        if score and st:
            score += 2 if a.get("Region", "").upper() == st else -1
        if score and a.get("Country") == "US":
            score += 0.5
        if score > best_score:
            best, best_score = a, score
    if not best:
        return None
    return {"kind": "area", "host": best["Hostname"], "state": best.get("Region") if best.get("Country") == "US" else None,
            "label": best.get("Description") or best["Hostname"]}


async def craigslist(q: str, where: dict, radius: int, vpn: bool) -> list[dict]:
    if where["kind"] == "zip":
        url = "https://www.craigslist.org/search/sss?" + urlencode(
            {"query": q, "postal": where["zip"], "search_distance": radius})
    else:
        url = f"https://{where['host']}.craigslist.org/search/sss?" + urlencode({"query": q})
    r = await net.client(vpn).get(url)
    r.raise_for_status()
    out = []
    for i, li in enumerate(HTMLParser(r.text).css("li.cl-static-search-result")):
        a = li.css_first("a")
        if not a or not (href := a.attributes.get("href")):
            continue
        title = (li.css_first(".title").text(strip=True) if li.css_first(".title") else li.attributes.get("title", ""))
        price = li.css_first(".price")
        place = li.css_first(".location")
        item = {"url": href, "title": title, "shop": "craigslist", "src_rank": i,
                "location": place.text(strip=True) if place else where["label"], "via": "craigslist",
                "snippet": ""}
        if price and (m := PRICE.search(price.text())):
            item["price"] = _f(m.group(1))
        out.append(item)
    return out


def marketplace_link(q: str) -> dict:
    """Facebook Marketplace can't be searched without a logged-in session, so we hand off a link
    (it opens in your browser and uses the location set in your Facebook account)."""
    return {"url": "https://www.facebook.com/marketplace/search/?query=" + quote_plus(q),
            "title": f"Search Facebook Marketplace for “{q}”", "shop": "marketplace", "handoff": True,
            "snippet": "Opens Facebook (requires your login; uses your Marketplace location). "
                       "Sharxearch can't search Marketplace itself."}


# ------------------------------------------------------------------ eBay Browse API (optional)

EBAY_ID = os.environ.get("SHARXEARCH_EBAY_CLIENT_ID", "")
EBAY_SECRET = os.environ.get("SHARXEARCH_EBAY_CLIENT_SECRET", "")
_ebay_token: tuple[float, str] | None = None


def ebay_api_enabled() -> bool:
    return bool(EBAY_ID and EBAY_SECRET)


async def _token(c: httpx.AsyncClient) -> str:
    global _ebay_token
    if _ebay_token and _ebay_token[0] > time.time() + 60:
        return _ebay_token[1]
    basic = base64.b64encode(f"{EBAY_ID}:{EBAY_SECRET}".encode()).decode()
    r = await c.post("https://api.ebay.com/identity/v1/oauth2/token",
                     headers={"Authorization": f"Basic {basic}", "Content-Type": "application/x-www-form-urlencoded"},
                     data={"grant_type": "client_credentials", "scope": "https://api.ebay.com/oauth/api_scope"})
    r.raise_for_status()
    j = r.json()
    _ebay_token = (time.time() + int(j.get("expires_in", 7200)), j["access_token"])
    return _ebay_token[1]


async def ebay_api(q: str, zip_code: str | None, vpn: bool, page: int) -> list[dict]:
    c = net.client(vpn)
    headers = {"Authorization": f"Bearer {await _token(c)}", "X-EBAY-C-MARKETPLACE-ID": "EBAY_US"}
    if zip_code:   # lets eBay quote real shipping to that zip
        headers["X-EBAY-C-ENDUSERCTX"] = f"contextualLocation=country%3DUS%2Czip%3D{zip_code}"
    r = await c.get("https://api.ebay.com/buy/browse/v1/item_summary/search",
                    params={"q": q, "limit": 50, "offset": 50 * (page - 1)}, headers=headers)
    r.raise_for_status()
    out = []
    for i, it in enumerate(r.json().get("itemSummaries", [])):
        loc = it.get("itemLocation", {})
        ship = next((float(o["shippingCost"]["value"]) for o in it.get("shippingOptions", [])
                     if o.get("shippingCost", {}).get("value") is not None), None)
        price = it.get("price", {}).get("value")
        bits = [it.get("condition", ""), ", ".join(o.lower().replace("_", " ") for o in it.get("buyingOptions", []))]
        if (s := it.get("seller")):
            bits.append(f"seller {s.get('username', '')} ({s.get('feedbackPercentage', '?')}%)")
        out.append({"url": it.get("itemWebUrl", ""), "title": it.get("title", ""), "shop": "ebay", "via": "ebay-api",
                    "price": float(price) if price else None, "shipping": ship, "src_rank": i,
                    "location": ", ".join(x for x in (loc.get("city"), loc.get("stateOrProvince"), loc.get("country")) if x),
                    "country": loc.get("country"), "thumb_src": (it.get("image") or {}).get("imageUrl"),
                    "snippet": " · ".join(b for b in bits if b)})
    # US listings first, otherwise keep eBay's best-match order
    out.sort(key=lambda x: (x.get("country") not in (None, "US"), x["src_rank"]))
    return out


# ------------------------------------------------------------------ metasearch plan for stores

SHOP_DOMAINS = {"ebay.com": "ebay", "amazon.com": "amazon", "walmart.com": "walmart", "etsy.com": "etsy",
                "alibaba.com": "alibaba", "aliexpress.com": "aliexpress", "aliexpress.us": "aliexpress",
                "target.com": "target", "bestbuy.com": "bestbuy", "newegg.com": "newegg", "mercari.com": "mercari",
                "offerup.com": "offerup", "craigslist.org": "craigslist", "facebook.com": "marketplace",
                "reddit.com": "forum"}


def shop_of(domain: str) -> str:
    parts = domain.split(".")
    for i in range(len(parts) - 1):
        if (s := SHOP_DOMAINS.get(".".join(parts[i:]))):
            return s
    return "shop"


def plan(q: str, ebay_via_web: bool, specialty: bool) -> list[tuple[str, str]]:
    """(query, via) pairs; the caller spreads them across engines and throttles them."""
    p = [(f"{q} price", "shops"), (f"{q} buy", "shops"),
         (f"{q} site:amazon.com", "amazon"), (f"{q} site:walmart.com", "walmart"),
         (f"{q} site:etsy.com", "etsy"), (f"{q} site:alibaba.com", "alibaba"),
         (f"{q} site:aliexpress.com", "aliexpress"), (f"{q} site:mercari.com", "mercari")]
    if ebay_via_web:
        p.insert(0, (f"{q} site:ebay.com/itm", "ebay"))
    if specialty:
        p += [(f"{q} for sale forum", "vendor-forum"), (f"{q} site:reddit.com for sale", "vendor-forum"),
              (f"{q} handmade OR custom OR small batch maker", "maker")]
    return p
