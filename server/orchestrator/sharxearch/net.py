"""Outbound HTTP for things the orchestrator fetches itself (Craigslist, eBay API, thumbnails,
file-size probes). With vpn=True every request goes through the VPN namespace's SOCKS proxy,
and fails closed if the tunnel isn't up - never silently out the residential line."""
from __future__ import annotations

import os
from pathlib import Path

import httpx

VPN_PROXY = os.environ.get("SHARXEARCH_VPN_PROXY", "socks5h://10.200.0.2:1080")   # h = DNS resolves inside the tunnel
VPN_FLAG = Path(os.environ.get("SHARXEARCH_VPN_FLAG", "/run/sharxearch/vpn-up"))
# A normal browser UA: sites serve their plain no-JS HTML to it (same as SearXNG does).
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36"
HEADERS ={"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"}


class VPNDown(Exception):
    pass


def vpn_up() -> bool:
    return VPN_FLAG.exists()


_direct = httpx.AsyncClient(timeout=15, headers=HEADERS, follow_redirects=True)
_vpn = httpx.AsyncClient(timeout=20, headers=HEADERS, follow_redirects=True, proxy=VPN_PROXY)


def client(vpn: bool) -> httpx.AsyncClient:
    if vpn:
        if not vpn_up():
            raise VPNDown()
        return _vpn
    return _direct
