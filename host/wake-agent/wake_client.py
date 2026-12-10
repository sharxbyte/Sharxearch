"""Minimal client for the Sharxearch wake agent (used by the browser launcher and for testing).

    python wake_client.py --url http://127.0.0.1:38470 --device win-browser --key <key> wake
    python wake_client.py ... status
    python wake_client.py ... wait     # wake, then block until search is ready
"""
from __future__ import annotations

import argparse
import json
import secrets
import sys
import time
import urllib.error
import urllib.request

from wake_agent import sign


def call(url: str, device: str, key: str, method: str, path: str, timeout: float = 20) -> dict:
    ts = str(int(time.time()))
    nonce = secrets.token_hex(16)
    req = urllib.request.Request(url.rstrip("/") + path, method=method, data=b"" if method == "POST" else None)
    req.add_header("X-Sharxearch-Device", device)
    req.add_header("X-Sharxearch-Ts", ts)
    req.add_header("X-Sharxearch-Nonce", nonce)
    req.add_header("X-Sharxearch-Sig", sign(key, method, path, ts, nonce, device))
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read() or b"{}")


def wake_and_wait(url: str, device: str, key: str, timeout: float = 180) -> dict:
    st = call(url, device, key, "POST", "/v1/wake")
    deadline = time.time() + timeout
    while st.get("search") != "ready" and time.time() < deadline:
        time.sleep(2)
        st = call(url, device, key, "GET", "/v1/status")
    return st


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--url", default="http://127.0.0.1:38470")
    p.add_argument("--device", required=True)
    p.add_argument("--key", required=True)
    p.add_argument("action", choices=["wake", "status", "wait"])
    a = p.parse_args()
    try:
        if a.action == "wake":
            out = call(a.url, a.device, a.key, "POST", "/v1/wake")
        elif a.action == "status":
            out = call(a.url, a.device, a.key, "GET", "/v1/status")
        else:
            out = wake_and_wait(a.url, a.device, a.key)
    except urllib.error.HTTPError as e:
        print(f"HTTP {e.code}", file=sys.stderr)
        return 1
    print(json.dumps(out))
    return 0


if __name__ == "__main__":
    sys.exit(main())
