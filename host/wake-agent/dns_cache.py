"""Tailnet DNS cache, run by the wake agent on the always-on host.

Tailnet devices use it as their DNS server (Tailscale admin console > DNS > Global nameservers: this
PC's Tailscale IP, with "Override local DNS" on). It answers from its cache, refreshes names in use
before they expire, keeps a set of common sites warm, and keeps answering from the cache when no
upstream can be reached (serve-stale, RFC 8767), so sites you use keep resolving through an outage.

Upstreams
  * tailnet names (*.ts.net, reverse lookups of 100.64.0.0/10): Tailscale's resolver, 100.100.100.100,
    when MagicDNS is on (devices normally answer these themselves); otherwise the upstreams below
  * everything else: Quad9 over DNS-over-TLS (Cloudflare DoT second, plain Quad9 last), or with
    "DNS through VPN" on: the VPN provider's resolver through the search VM's VPN tunnel (the VM's SOCKS proxy on
    127.0.0.1:38521). While the VM is waking, or if the tunnel is down, encrypted DoT is used instead;
    never plain DNS.

Privacy
  * Nothing is logged: no names, no clients, no counts per name.
  * On disk (dns.sqlite3 with its own key file, apart from search history, so "Clear my history" leaves
    it alone) every entry is keyed by HMAC(dns.key, name|type|class) and its answer is AES-GCM encrypted
    under a key derived from the name. The file can't be listed or read back into the names looked up:
    an entry can only be found by asking for that exact name again. Rows carry only a day number (for
    pruning), never a time of lookup. Names are kept in memory only, for refreshing.
"""
from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import logging
import os
import random
import secrets
import socket
import socketserver
import sqlite3
import ssl
import struct
import threading
import time
from collections import OrderedDict
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

log = logging.getLogger("sharxearch-agent.dns")

MIN_TTL, MAX_TTL = 30, 86400
NEG_MIN_TTL, NEG_MAX_TTL = 30, 900
STALE_TTL = 30                 # TTL given on a stale answer
STALE_MAX = 7 * 86400          # never serve anything older than this
MEM_MAX = 20000
UPSTREAM_TIMEOUT = 2.5
OPT = 41

# Kept warm so they resolve even when the upstream is down (the list itself is public, not your history).
COMMON = """google.com www.google.com youtube.com www.youtube.com i.ytimg.com googlevideo.com gstatic.com
fonts.gstatic.com fonts.googleapis.com apis.google.com accounts.google.com mail.google.com drive.google.com
docs.google.com maps.google.com play.google.com android.clients.google.com wikipedia.org en.wikipedia.org
upload.wikimedia.org reddit.com www.reddit.com i.redd.it preview.redd.it github.com api.github.com
raw.githubusercontent.com objects.githubusercontent.com amazon.com www.amazon.com m.media-amazon.com
microsoft.com www.microsoft.com login.microsoftonline.com outlook.office.com outlook.live.com bing.com
www.bing.com apple.com www.apple.com icloud.com cloudflare.com one.one.one.one duckduckgo.com
stackoverflow.com facebook.com www.facebook.com instagram.com www.instagram.com whatsapp.com
web.whatsapp.com x.com twitter.com t.co netflix.com www.netflix.com spotify.com open.spotify.com
twitch.tv discord.com gateway.discord.gg cdn.discordapp.com ebay.com www.ebay.com craigslist.org
weather.com accuweather.com imdb.com linkedin.com www.linkedin.com yahoo.com news.ycombinator.com
tailscale.com login.tailscale.com controlplane.tailscale.com derp1.tailscale.com protonvpn.com
proton.me account.proton.me teamviewer.com lmstudio.ai huggingface.co cdn-lfs.huggingface.co
openai.com chatgpt.com anthropic.com claude.ai pypi.org files.pythonhosted.org""".split()


# --------------------------------------------------------------------------- wire format

class BadPacket(ValueError):
    pass


def _name(buf: bytes, off: int) -> tuple[str, int]:
    """Read a (possibly compressed) name; returns (lower-case dotted name, offset after it)."""
    labels, end, jumps = [], None, 0
    while True:
        if off >= len(buf):
            raise BadPacket("name")
        n = buf[off]
        if n == 0:
            off += 1
            break
        if n & 0xC0 == 0xC0:
            if off + 1 >= len(buf) or jumps > 20:
                raise BadPacket("pointer")
            end = end if end is not None else off + 2
            off = ((n & 0x3F) << 8) | buf[off + 1]
            jumps += 1
            continue
        if n & 0xC0:
            raise BadPacket("label")
        labels.append(buf[off + 1:off + 1 + n].decode("ascii", "replace").lower())
        off += 1 + n
    return ".".join(labels), (end if end is not None else off)


def _rrs(buf: bytes, off: int, count: int) -> tuple[list[tuple[int, int, int, int]], int]:
    """[(rr_start, type, ttl_offset, rr_end)] for `count` records from `off`."""
    out = []
    for _ in range(count):
        start = off
        _, off = _name(buf, off)
        if off + 10 > len(buf):
            raise BadPacket("rr")
        rtype, _, _, rdlen = struct.unpack("!HHIH", buf[off:off + 10])
        ttl_off = off + 4
        off += 10 + rdlen
        if off > len(buf):
            raise BadPacket("rdata")
        out.append((start, rtype, ttl_off, off))
    return out, off


class Query:
    __slots__ = ("id", "flags", "name", "qtype", "qclass", "question", "edns", "udp_size", "raw")

    def __init__(self, pkt: bytes):
        if len(pkt) < 12:
            raise BadPacket("short")
        self.id, self.flags, qd, an, ns, ar = struct.unpack("!6H", pkt[:12])
        if self.flags & 0x8000 or qd != 1:
            raise BadPacket("not a query")
        self.name, off = _name(pkt, 12)
        if off + 4 > len(pkt):
            raise BadPacket("question")
        self.qtype, self.qclass = struct.unpack("!HH", pkt[off:off + 4])
        self.question = pkt[12:off + 4]
        self.edns, self.udp_size = False, 512
        try:
            rrs, _ = _rrs(pkt, off + 4, an + ns + ar)
            for start, rtype, ttl_off, _end in rrs:
                if rtype == OPT:
                    self.edns = True
                    self.udp_size = max(512, struct.unpack("!H", pkt[ttl_off - 2:ttl_off])[0])
        except BadPacket:
            pass
        self.raw = pkt

    @property
    def opcode(self) -> int:
        return (self.flags >> 11) & 0xF

    @property
    def key(self) -> tuple[str, int, int]:
        return self.name, self.qtype, self.qclass


def build_query(name: str, qtype: int, qclass: int = 1) -> tuple[int, bytes]:
    qid = random.randrange(65536)
    qname = b"".join(bytes([len(p)]) + p.encode("ascii", "ignore") for p in name.split(".") if p) + b"\0"
    opt = b"\0" + struct.pack("!HHIH", OPT, 1232, 0, 0)
    return qid, struct.pack("!6H", qid, 0x0100, 1, 0, 0, 1) + qname + struct.pack("!HH", qtype, qclass) + opt


def answer_ttl(resp: bytes) -> tuple[int, int] | None:
    """(rcode, ttl to cache for) of an upstream answer, or None if it shouldn't be cached."""
    _, flags, qd, an, ns, ar = struct.unpack("!6H", resp[:12])
    rcode = flags & 0xF
    if flags & 0x0200 or rcode not in (0, 3):          # truncated, or SERVFAIL / REFUSED / ...
        return None
    off = 12
    for _ in range(qd):
        _, off = _name(resp, off)
        off += 4
    rrs, _ = _rrs(resp, off, an + ns + ar)
    ttls = [struct.unpack("!I", resp[t:t + 4])[0] for _, rtype, t, _ in rrs if rtype != OPT]
    if an and rcode == 0:
        return rcode, max(MIN_TTL, min(MAX_TTL, min(ttls)))
    return rcode, max(NEG_MIN_TTL, min(NEG_MAX_TTL, min(ttls) if ttls else 60))


def shape_reply(resp: bytes, q: Query, age: float, stale: bool, limit: int) -> bytes:
    """A cached answer for this client: its ID and question spelling, TTLs counted down, OPT only if the
    client sent one, and truncated (TC) if it won't fit the client's UDP size (limit=0: TCP, no limit)."""
    buf = bytearray(resp)
    _, flags, qd, an, ns, ar = struct.unpack("!6H", resp[:12])
    struct.pack_into("!H", buf, 0, q.id)
    struct.pack_into("!H", buf, 2, (flags & ~0x0100) | (q.flags & 0x0100) | 0x8080)   # QR, RA, client's RD
    off = 12
    for _ in range(qd):
        _, off = _name(resp, off)
        off += 4
    if off - 12 == len(q.question):
        buf[12:off] = q.question                            # same name, the client's letter case (0x20)
    rrs, _ = _rrs(resp, off, an + ns + ar)
    for _start, rtype, t, _end in rrs:
        if rtype == OPT:
            continue
        ttl = STALE_TTL if stale else max(0, struct.unpack("!I", resp[t:t + 4])[0] - int(age))
        struct.pack_into("!I", buf, t, ttl)
    if not q.edns and rrs and rrs[-1][1] == OPT:            # client didn't speak EDNS: drop the OPT record
        del buf[rrs[-1][0]:rrs[-1][3]]
        struct.pack_into("!H", buf, 10, ar - 1)
    if limit and len(buf) > limit:
        head = bytearray(buf[:12])
        struct.pack_into("!H", head, 2, struct.unpack("!H", head[2:4])[0] | 0x0200)
        struct.pack_into("!4H", head, 4, 1, 0, 0, 0)
        return bytes(head) + q.question
    return bytes(buf)


def error_reply(q: Query, rcode: int) -> bytes:
    flags = 0x8080 | (q.flags & 0x7900) | rcode
    return struct.pack("!6H", q.id, flags, 1, 0, 0, 0) + q.question


# --------------------------------------------------------------------------- upstreams

def _recv_exact(s: socket.socket, n: int) -> bytes:
    data = b""
    while len(data) < n:
        chunk = s.recv(n - len(data))
        if not chunk:
            raise ConnectionError("closed")
        data += chunk
    return data


def _tcp_exchange(s: socket.socket, wire: bytes) -> bytes:
    s.sendall(struct.pack("!H", len(wire)) + wire)
    n = struct.unpack("!H", _recv_exact(s, 2))[0]
    return _recv_exact(s, n)


class Upstream:
    name = "upstream"
    encrypted = True

    def exchange(self, wire: bytes) -> bytes:
        raise NotImplementedError


class Udp(Upstream):
    def __init__(self, ip: str, name: str, encrypted: bool = False):
        self.ip, self.name, self.encrypted = ip, name, encrypted

    def exchange(self, wire: bytes) -> bytes:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.settimeout(UPSTREAM_TIMEOUT)
            s.sendto(wire, (self.ip, 53))
            deadline = time.time() + UPSTREAM_TIMEOUT
            while time.time() < deadline:
                data, addr = s.recvfrom(65535)
                if addr[0] == self.ip and data[:2] == wire[:2]:
                    if struct.unpack("!H", data[2:4])[0] & 0x0200:     # truncated: ask again over TCP
                        with socket.create_connection((self.ip, 53), timeout=UPSTREAM_TIMEOUT) as t:
                            return _tcp_exchange(t, wire)
                    return data
        raise TimeoutError(self.name)


class Dot(Upstream):
    """DNS over TLS (RFC 7858) with a few reused connections."""

    def __init__(self, ip: str, sni: str, name: str):
        self.ip, self.sni, self.name = ip, sni, name
        self.ctx = ssl.create_default_context()
        self.pool: list[ssl.SSLSocket] = []
        self.lock = threading.Lock()

    def _connect(self) -> ssl.SSLSocket:
        raw = socket.create_connection((self.ip, 853), timeout=UPSTREAM_TIMEOUT)
        return self.ctx.wrap_socket(raw, server_hostname=self.sni)

    def exchange(self, wire: bytes) -> bytes:
        for attempt in range(2):
            with self.lock:
                s = self.pool.pop() if self.pool else None
            fresh = s is None
            try:
                s = s or self._connect()
                s.settimeout(UPSTREAM_TIMEOUT)
                resp = _tcp_exchange(s, wire)
                with self.lock:
                    if len(self.pool) < 4:
                        self.pool.append(s)
                        s = None
                if s is not None:
                    s.close()
                return resp
            except (OSError, ConnectionError):
                if s is not None:
                    try:
                        s.close()
                    except OSError:
                        pass
                if fresh:
                    raise
        raise ConnectionError(self.name)


class SocksTcp(Upstream):
    """Plain DNS over TCP to a resolver reached through a SOCKS5 proxy (the VM's VPN tunnel)."""

    def __init__(self, proxy: tuple[str, int], resolver: str, name: str):
        self.proxy, self.resolver, self.name = proxy, resolver, name

    def exchange(self, wire: bytes) -> bytes:
        with socket.create_connection(self.proxy, timeout=UPSTREAM_TIMEOUT) as s:
            s.settimeout(UPSTREAM_TIMEOUT)
            s.sendall(b"\x05\x01\x00")
            if _recv_exact(s, 2) != b"\x05\x00":
                raise ConnectionError("socks auth")
            s.sendall(b"\x05\x01\x00\x01" + socket.inet_aton(self.resolver) + struct.pack("!H", 53))
            head = _recv_exact(s, 4)
            if head[1] != 0:
                raise ConnectionError(f"socks connect {head[1]}")
            _recv_exact(s, {1: 4 + 2, 4: 16 + 2}.get(head[3], 0) or (_recv_exact(s, 1)[0] + 2))
            return _tcp_exchange(s, wire)


TAILNET = ipaddress.ip_network("100.64.0.0/10")


def tailnet_name(name: str) -> bool:
    if name == "ts.net" or name.endswith(".ts.net"):
        return True
    if name.endswith(".in-addr.arpa"):
        parts = name.split(".")[:-2]
        if len(parts) == 4 and all(p.isdigit() for p in parts):
            try:
                return ipaddress.ip_address(".".join(reversed(parts))) in TAILNET
            except ValueError:
                return False
    return False


# --------------------------------------------------------------------------- opaque store

class OpaqueStore:
    def __init__(self, folder: Path):
        folder.mkdir(parents=True, exist_ok=True)
        self.key = self._master(folder / "dns.key")
        self.db = sqlite3.connect(folder / "dns.sqlite3", check_same_thread=False, isolation_level=None)
        self.db.execute("PRAGMA secure_delete = ON")
        self.db.execute("PRAGMA journal_mode = WAL")
        self.db.execute("CREATE TABLE IF NOT EXISTS e (k BLOB PRIMARY KEY, v BLOB NOT NULL, day INTEGER NOT NULL)"
                        " WITHOUT ROWID")
        self.lock = threading.Lock()

    @staticmethod
    def _master(path: Path) -> bytes:
        try:
            data = path.read_bytes()
            if len(data) == 32:
                return data
        except FileNotFoundError:
            pass
        key = secrets.token_bytes(32)
        tmp = path.with_suffix(".tmp")
        tmp.write_bytes(key)
        os.replace(tmp, path)
        return key

    def _mac(self, label: str, k: tuple) -> bytes:
        return hmac.new(self.key, (label + "\x1f" + "\x1f".join(map(str, k))).encode(), hashlib.sha256).digest()

    def get(self, k: tuple) -> tuple[float, int, bytes] | None:
        with self.lock:
            row = self.db.execute("SELECT v FROM e WHERE k = ?", (self._mac("k", k),)).fetchone()
        if not row:
            return None
        try:
            blob = AESGCM(self._mac("enc", k)).decrypt(row[0][:12], row[0][12:], None)
        except (InvalidTag, ValueError):
            return None
        stored, ttl = struct.unpack("!dI", blob[:12])
        return stored, ttl, blob[12:]

    def put(self, k: tuple, stored: float, ttl: int, wire: bytes) -> None:
        nonce = secrets.token_bytes(12)
        blob = nonce + AESGCM(self._mac("enc", k)).encrypt(nonce, struct.pack("!dI", stored, ttl) + wire, None)
        with self.lock:
            self.db.execute("INSERT OR REPLACE INTO e(k, v, day) VALUES (?, ?, ?)",
                            (self._mac("k", k), blob, int(time.time() // 86400)))

    def prune(self) -> None:
        with self.lock:
            self.db.execute("DELETE FROM e WHERE day < ?", (int((time.time() - STALE_MAX) // 86400) - 1,))
            self.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    def count(self) -> int:
        with self.lock:
            return self.db.execute("SELECT COUNT(*) FROM e").fetchone()[0]


# --------------------------------------------------------------------------- resolver

class Entry:
    __slots__ = ("wire", "stored", "ttl", "hits", "used")

    def __init__(self, wire: bytes, stored: float, ttl: int):
        self.wire, self.stored, self.ttl, self.hits, self.used = wire, stored, ttl, 0, time.time()


class Resolver:
    def __init__(self, folder: Path, settings_path: Path, vm=None, socks=("127.0.0.1", 38521),
                 vpn_resolver: str = "10.2.0.1"):
        self.store = OpaqueStore(folder)
        self.settings_path = settings_path
        self.vm = vm
        self.mem: OrderedDict[tuple, Entry] = OrderedDict()
        self.lock = threading.Lock()
        self.inflight: dict[tuple, threading.Event] = {}
        self.magic = Udp("100.100.100.100", "tailscale")
        self.direct = [Dot("9.9.9.9", "dns.quad9.net", "quad9-dot"), Dot("1.1.1.1", "cloudflare-dns.com", "cf-dot"),
                       Udp("9.9.9.9", "quad9")]
        self.vpn = SocksTcp(socks, vpn_resolver, "vpn")
        self.last_ok: dict[str, float] = {}
        self.last_wake = 0.0
        self.magic_down_until = 0.0
        self.stats = {"answered": 0, "cached": 0, "stale": 0, "failed": 0}   # totals only, no names

    # -- settings (VPN toggle), stored apart from the cache
    @property
    def vpn_on(self) -> bool:
        try:
            return bool(json.loads(self.settings_path.read_text()).get("vpn"))
        except (OSError, ValueError):
            return False

    def set_vpn(self, on: bool) -> None:
        tmp = self.settings_path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"vpn": bool(on)}))
        os.replace(tmp, self.settings_path)

    # -- cache
    def _lookup(self, k: tuple) -> Entry | None:
        with self.lock:
            e = self.mem.get(k)
            if e:
                self.mem.move_to_end(k)
                return e
        got = self.store.get(k)
        if not got:
            return None
        e = Entry(got[2], got[0], got[1])
        self._remember(k, e)
        return e

    def _remember(self, k: tuple, e: Entry) -> None:
        with self.lock:
            old = self.mem.get(k)
            if old:
                e.hits, e.used = old.hits, old.used
            self.mem[k] = e
            self.mem.move_to_end(k)
            while len(self.mem) > MEM_MAX:
                self.mem.popitem(last=False)

    # -- upstream
    def _route(self, name: str) -> list[Upstream]:
        if tailnet_name(name):                              # MagicDNS when it answers (it may be off)
            return ([self.magic] if time.time() > self.magic_down_until else []) + self.direct
        if self.vpn_on:
            return [self.vpn, *[u for u in self.direct if u.encrypted]]
        return self.direct

    def fetch(self, k: tuple) -> Entry | None:
        """Ask upstream (one request per name at a time) and cache the answer."""
        with self.lock:
            ev = self.inflight.get(k)
            mine = ev is None
            if mine:
                ev = self.inflight[k] = threading.Event()
        if not mine:
            t0 = time.time()
            ev.wait(UPSTREAM_TIMEOUT * 3)
            with self.lock:
                e = self.mem.get(k)
            return e if e and e.stored >= t0 - 1 else None
        try:
            name, qtype, qclass = k
            for up in self._route(name):
                qid, wire = build_query(name, qtype, qclass)
                try:
                    resp = up.exchange(wire)
                except Exception:
                    if up is self.magic:
                        self.magic_down_until = time.time() + 300
                    if up is self.vpn and self.vm is not None and time.time() - self.last_wake > 60:
                        self.last_wake = time.time()
                        threading.Thread(target=self.vm.wake, daemon=True).start()   # tunnel lives in the VM
                    continue
                if len(resp) < 12 or resp[:2] != wire[:2]:
                    continue
                self.last_ok[up.name] = time.time()
                verdict = answer_ttl(resp)
                if verdict is None:
                    if (struct.unpack("!H", resp[2:4])[0] & 0xF) == 2:   # SERVFAIL: try the next upstream
                        continue
                    return Entry(resp, time.time(), 0)                    # pass through, don't cache
                e = Entry(resp, time.time(), verdict[1])
                self._remember(k, e)
                self.store.put(k, e.stored, e.ttl, resp)
                return e
            return None
        finally:
            with self.lock:
                self.inflight.pop(k, None)
            ev.set()

    def _refresh_later(self, k: tuple) -> None:
        threading.Thread(target=self.fetch, args=(k,), daemon=True).start()

    # -- serving
    def handle(self, pkt: bytes, limit: int) -> bytes | None:
        try:
            q = Query(pkt)
        except BadPacket:
            return None
        if q.opcode != 0:
            return error_reply(q, 4)                        # NOTIMP
        if q.qtype in (252, 255):                           # AXFR / ANY
            return error_reply(q, 5)
        k = q.key
        e = self._lookup(k)
        now = time.time()
        if e and e.ttl and now - e.stored < e.ttl:
            e.hits += 1
            e.used = now
            if e.hits >= 2 and e.ttl - (now - e.stored) < max(10, e.ttl * 0.1):
                self._refresh_later(k)                      # popular and nearly expired: refresh now
            self.stats["cached"] += 1
            return shape_reply(e.wire, q, now - e.stored, False, limit)
        fresh = self.fetch(k)
        if fresh:
            fresh.hits += 1
            fresh.used = now
            self.stats["answered"] += 1
            return shape_reply(fresh.wire, q, 0, False, limit)
        if e and now - e.stored < STALE_MAX:
            self.stats["stale"] += 1                        # upstream down: the last answer, briefly valid
            return shape_reply(e.wire, q, 0, True, limit)
        self.stats["failed"] += 1
        return error_reply(q, 2)

    # -- background upkeep
    def upkeep(self, stop: threading.Event) -> None:
        last_common = 0.0
        last_prune = time.time()
        while not stop.wait(60):
            now = time.time()
            with self.lock:
                due = [k for k, e in self.mem.items()
                       if e.hits >= 3 and now - e.used < 6 * 3600 and e.ttl and e.ttl - (now - e.stored) < 120]
            for k in due[:50]:
                self.fetch(k)
            if now - last_common > 6 * 3600:
                last_common = now
                for name in COMMON:
                    for qtype in (1, 28):
                        if stop.is_set():
                            return
                        e = self._lookup((name, qtype, 1))
                        if not e or now - e.stored > e.ttl * 0.5:
                            self.fetch((name, qtype, 1))
                        time.sleep(0.05)
            if now - last_prune > 86400:
                last_prune = now
                self.store.prune()

    def status(self) -> dict:
        return {"vpn": self.vpn_on, "entries": self.store.count(), "in_memory": len(self.mem),
                "upstreams_ok": {n: int(time.time() - t) for n, t in self.last_ok.items()}, **self.stats}


# --------------------------------------------------------------------------- listeners

class _Udp(socketserver.ThreadingMixIn, socketserver.UDPServer):
    daemon_threads = True
    allow_reuse_address = False


class _Tcp(socketserver.ThreadingMixIn, socketserver.TCPServer):
    daemon_threads = True
    allow_reuse_address = False


def serve(resolver: Resolver, host: str, port: int = 53) -> list[socketserver.BaseServer]:
    class UdpHandler(socketserver.BaseRequestHandler):
        def handle(self):
            pkt, sock = self.request
            try:
                q_edns = Query(pkt)
                limit = min(q_edns.udp_size, 1232) if q_edns.edns else 512
            except BadPacket:
                return
            out = resolver.handle(pkt, limit)
            if out:
                sock.sendto(out, self.client_address)

    class TcpHandler(socketserver.BaseRequestHandler):
        def handle(self):
            s = self.request
            s.settimeout(10)
            try:
                for _ in range(100):
                    n = struct.unpack("!H", _recv_exact(s, 2))[0]
                    out = resolver.handle(_recv_exact(s, n), 0)
                    if not out:
                        return
                    s.sendall(struct.pack("!H", len(out)) + out)
            except (OSError, ConnectionError, struct.error):
                return

    servers: list[socketserver.BaseServer] = [_Udp((host, port), UdpHandler), _Tcp((host, port), TcpHandler)]
    for srv in servers:
        threading.Thread(target=srv.serve_forever, name=f"dns-{type(srv).__name__}", daemon=True).start()
    log.info("tailnet DNS cache on %s:%s", host, port)
    return servers
