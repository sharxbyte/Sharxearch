"""Image helpers: perceptual hashing (reverse image search) and signed thumbnail proxy URLs.

Thumbnails are fetched by the server (through the VPN when the search was a VPN search) so the
browser never contacts image hosts directly while you're just looking at results."""
from __future__ import annotations

import base64
import hashlib
import hmac
import io
import os
import secrets
from pathlib import Path
from urllib.parse import urlencode, urlsplit

import numpy as np
from PIL import Image, ImageOps

Image.MAX_IMAGE_PIXELS = 60_000_000           # refuse decompression bombs

_N = 32
_DCT = np.cos(np.pi * (2 * np.arange(_N)[None, :] + 1) * np.arange(_N)[:, None] / (2 * _N))


def open_image(data: bytes) -> Image.Image:
    img = Image.open(io.BytesIO(data))
    img.load()
    return ImageOps.exif_transpose(img).convert("RGB")


def phash(img: Image.Image) -> int:
    """64-bit DCT perceptual hash (same idea as imagehash.phash)."""
    g = np.asarray(img.convert("L").resize((_N, _N), Image.Resampling.LANCZOS), dtype=np.float64)
    low = (_DCT @ g @ _DCT.T)[:8, :8].flatten()
    med = np.median(low[1:])                  # skip the DC term
    return int("".join("1" if v > med else "0" for v in low), 2)


def hamming(a: int, b: int) -> int:
    return (a ^ b).bit_count()


def to_jpeg_b64(img: Image.Image, max_side: int = 768) -> str:
    img = img.copy()
    img.thumbnail((max_side, max_side))
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=85)
    return base64.b64encode(buf.getvalue()).decode()


# ---------------------------------------------------------------- signed proxy URLs

def _key() -> bytes:
    path = Path(os.environ.get("SHARXEARCH_DATA", "/var/lib/sharxearch")) / "img-proxy.key"
    try:
        return path.read_bytes()
    except FileNotFoundError:
        k = secrets.token_bytes(32)
        path.write_bytes(k)
        path.chmod(0o600)
        return k


_KEY: bytes | None = None


def _sig(url: str, vpn: bool) -> str:
    global _KEY
    if _KEY is None:
        _KEY = _key()
    return hmac.new(_KEY, f"{int(vpn)}|{url}".encode(), hashlib.sha256).hexdigest()[:32]


# Hosts whose robot policy forbids server-side fetching (Wikimedia answers 403 to any proxy).
# Direct searches let the browser load them itself; VPN searches leave them out rather than
# make a request outside the tunnel.
NO_PROXY = ("wikimedia.org", "wikipedia.org")


def proxied(url: str | None, vpn: bool) -> str | None:
    """Only URLs the server itself handed out can be fetched through /api/img (not an open proxy)."""
    if not url or not url.startswith(("http://", "https://")):
        return None
    if (urlsplit(url).hostname or "").endswith(NO_PROXY):
        return None if vpn else url
    return "/api/img?" + urlencode({"u": url, "v": int(vpn), "s": _sig(url, vpn)})


def fetchable(url: str | None) -> bool:
    return bool(url) and not (urlsplit(url).hostname or "").endswith(NO_PROXY)


def check(url: str, vpn: bool, sig: str) -> bool:
    return hmac.compare_digest(_sig(url, vpn), sig)
