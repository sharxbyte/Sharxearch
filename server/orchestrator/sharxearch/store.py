"""Server state in SQLite: blacklist, search suggestions, and opaque (hashed / encrypted) cache, tracking and votes."""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import sqlite3

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA synchronous=NORMAL;
CREATE TABLE IF NOT EXISTS blacklist (
    domain TEXT PRIMARY KEY,
    reason TEXT NOT NULL DEFAULT '',
    added REAL NOT NULL
);
-- per-user state: "owner" = all of the owner's devices; others keyed by Tailscale login
CREATE TABLE IF NOT EXISTS user_queries (
    user TEXT NOT NULL, q TEXT NOT NULL, count INTEGER NOT NULL DEFAULT 1, last REAL NOT NULL,
    PRIMARY KEY (user, q));

CREATE TABLE IF NOT EXISTS user_blacklist (     -- personal additions; the owner's list applies to everyone
    user TEXT NOT NULL, domain TEXT NOT NULL, reason TEXT NOT NULL DEFAULT '', added REAL NOT NULL,
    PRIMARY KEY (user, domain));
CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT NOT NULL);
-- The tables below hold no query, URL or result text. Rows are keyed by HMAC(store.key, ...), and
-- values are AES-GCM encrypted under a key derived from the query itself, so they can't be read back
-- into a list of searches, results or clicks: an entry can only be opened by asking the same question
-- again. store.key is a separate file. WITHOUT ROWID stores rows in hash order, not in the order made.
-- "new since your last search": per exact search (tab, query, options, page), when it last ran ...
CREATE TABLE IF NOT EXISTS runs2 (user TEXT NOT NULL, h BLOB NOT NULL, day INTEGER NOT NULL, enc BLOB NOT NULL,
    PRIMARY KEY (user, h)) WITHOUT ROWID;
-- ... and which results it has returned
CREATE TABLE IF NOT EXISTS seen2 (user TEXT NOT NULL, h BLOB NOT NULL, day INTEGER NOT NULL,
    PRIMARY KEY (user, h)) WITHOUT ROWID;
-- thumbs-up, "good fit for this search" (same query, same tab only); kept when history is cleared
CREATE TABLE IF NOT EXISTS likes2 (h BLOB PRIMARY KEY) WITHOUT ROWID;   -- also thumbs-down, muted words, demoted sites
-- saved engine answers (fallback when engines fail) and AI expansions
CREATE TABLE IF NOT EXISTS cache2 (k BLOB PRIMARY KEY, v BLOB NOT NULL, created REAL NOT NULL) WITHOUT ROWID;
"""

OWNER = "owner"


def normalize_url(url: str) -> str:
    s = urlsplit(url.strip())
    host = (s.hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    netloc = host + (f":{s.port}" if s.port and s.port not in (80, 443) else "")
    path = s.path.rstrip("/") or "/"
    return urlunsplit((s.scheme.lower() or "https", netloc, path, s.query, ""))


def domain_of(url: str) -> str:
    host = (urlsplit(url).hostname or "").lower()
    return host[4:] if host.startswith("www.") else host



class Store:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA secure_delete = ON")       # deleted rows are zeroed, not left in free pages
        self.db.executescript(SCHEMA)
        self._key_path = path.parent / "store.key"
        self._key: bytes | None = None
        self.lock = threading.Lock()
        if not self.db.execute("SELECT 1 FROM meta WHERE k = 'opaque_v1'").fetchone():
            # earlier versions kept the cache, result tracking and votes in plain text: drop them, then
            # rebuild the file so none of it survives in free pages or the write-ahead log
            self.db.executescript("""
                DROP TABLE IF EXISTS expansions; DROP TABLE IF EXISTS result_runs; DROP TABLE IF EXISTS result_seen;
                DROP TABLE IF EXISTS votes; DROP TABLE IF EXISTS likes;
                INSERT INTO meta(k, v) VALUES ('opaque_v1', '1');""")
            self.db.execute("VACUUM")
            self.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            try:
                (path.parent / "likes.key").unlink()
            except FileNotFoundError:
                pass
        if not self.db.execute("SELECT 1 FROM meta WHERE k = 'no_pages_v1'").fetchone():
            # v1 kept a plain-text index of every result page (URL, title, snippet) and which user saw it.
            # It is gone: drop it, then rebuild the file so nothing survives in free pages or the WAL.
            self.db.executescript("""
                DROP TRIGGER IF EXISTS pages_ai; DROP TRIGGER IF EXISTS pages_ad; DROP TRIGGER IF EXISTS pages_au;
                DROP TRIGGER IF EXISTS pages_ad_seen;
                DROP TABLE IF EXISTS pages_fts; DROP TABLE IF EXISTS page_seen; DROP TABLE IF EXISTS pages;
                DROP TABLE IF EXISTS queries;
                INSERT INTO meta(k, v) VALUES ('no_pages_v1', '1');""")
            self.db.execute("VACUUM")
            self.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    # --- blacklist: the owner's list applies to everyone; others can add personal entries
    def blacklist(self, user: str = OWNER) -> dict[str, str]:
        with self.lock:
            out = {r["domain"]: r["reason"] for r in self.db.execute("SELECT domain, reason FROM blacklist")}
            if user != OWNER:
                out.update({r["domain"]: r["reason"] for r in self.db.execute(
                    "SELECT domain, reason FROM user_blacklist WHERE user = ?", (user,))})
        return out

    def blacklist_add(self, domain: str, reason: str = "", user: str = OWNER) -> None:
        d = domain.lower().strip(".")
        with self.lock:
            if user == OWNER:
                self.db.execute("INSERT OR REPLACE INTO blacklist(domain, reason, added) VALUES (?, ?, ?)",
                                (d, reason[:200], time.time()))
            else:
                self.db.execute("INSERT OR REPLACE INTO user_blacklist(user, domain, reason, added) VALUES (?, ?, ?, ?)",
                                (user, d, reason[:200], time.time()))

    def blacklist_remove(self, domain: str, user: str = OWNER) -> None:
        with self.lock:
            if user == OWNER:
                self.db.execute("DELETE FROM blacklist WHERE domain = ?", (domain.lower(),))
            else:
                self.db.execute("DELETE FROM user_blacklist WHERE user = ? AND domain = ?", (user, domain.lower()))

    # --- keyed hashes and sealed values (see the comment above the opaque tables)
    def _master(self) -> bytes:
        if self._key is None:
            try:
                self._key = self._key_path.read_bytes()
            except FileNotFoundError:
                k = secrets.token_bytes(32)
                fd = os.open(self._key_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, "wb") as f:
                    f.write(k)
                self._key = k
        return self._key

    def _mac(self, label: str, *parts: str) -> bytes:
        return hmac.new(self._master(), "\x1f".join((label, *parts)).encode(), hashlib.sha256).digest()

    @staticmethod
    def _seal(key: bytes, data: bytes) -> bytes:
        nonce = secrets.token_bytes(12)
        return nonce + AESGCM(key).encrypt(nonce, data, None)

    @staticmethod
    def _unseal(key: bytes, blob: bytes) -> bytes | None:
        try:
            return AESGCM(key).decrypt(blob[:12], blob[12:], None)
        except (InvalidTag, ValueError):
            return None

    # --- cache (saved engine answers, AI expansions): opaque without the same key string
    def cache_get(self, key: str, max_age: float = 7 * 86400):
        with self.lock:
            row = self.db.execute("SELECT v, created FROM cache2 WHERE k = ?", (self._mac("cache", key),)).fetchone()
        if row and time.time() - row["created"] < max_age:
            data = self._unseal(self._mac("cache-enc", key), row["v"])
            return json.loads(data) if data is not None else None
        return None

    def cache_prune(self, max_age: float) -> None:
        with self.lock:
            self.db.execute("DELETE FROM cache2 WHERE created < ?", (time.time() - max_age,))

    def cache_put(self, key: str, value) -> None:
        blob = self._seal(self._mac("cache-enc", key), json.dumps(value).encode())
        with self.lock:
            self.db.execute("INSERT OR REPLACE INTO cache2(k, v, created) VALUES (?, ?, ?)",
                            (self._mac("cache", key), blob, time.time()))

    # --- query history (for suggestions), per user
    def note_query(self, q: str, user: str = OWNER) -> None:
        q = q.strip().lower()[:200]
        if not q:
            return
        with self.lock:
            self.db.execute("""INSERT INTO user_queries(user, q, count, last) VALUES (?, ?, 1, ?)
                               ON CONFLICT(user, q) DO UPDATE SET count = count + 1, last = excluded.last""",
                            (user, q, time.time()))

    def suggest(self, prefix: str, limit: int = 8, user: str = OWNER) -> list[str]:
        prefix = prefix.strip().lower()
        if not prefix:
            return []
        like = prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        with self.lock:
            rows = self.db.execute("""SELECT q FROM user_queries WHERE user = ? AND q LIKE ? ESCAPE '\\'
                                      ORDER BY count DESC, last DESC LIMIT ?""", (user, like, limit)).fetchall()
        return [r["q"] for r in rows]

    # --- new-result tracking and votes, per user
    def _known(self, table: str, user: str | None, hashes: list[bytes]) -> set[bytes]:
        found: set[bytes] = set()
        for i in range(0, len(hashes), 400):
            chunk = hashes[i:i + 400]
            marks = ",".join("?" * len(chunk))
            sql = (f"SELECT h FROM {table} WHERE user = ? AND h IN ({marks})" if user is not None
                   else f"SELECT h FROM {table} WHERE h IN ({marks})")
            found |= {r["h"] for r in self.db.execute(sql, ((user,) if user is not None else ()) + tuple(chunk))}
        return found

    def mark_seen(self, user: str, qkey: str, rkeys: list[str]) -> tuple[float | None, set[str]]:
        """Record the results of this run. Returns (time of the previous identical run or None,
        results never returned by an earlier identical run; empty on the first run)."""
        now = time.time()
        day = int(now // 86400)
        run_h, run_key = self._mac("run", user, qkey), self._mac("run-enc", user, qkey)
        by_hash = {self._mac("seen", user, qkey, k): k for k in dict.fromkeys(rkeys)}
        with self.lock:
            row = self.db.execute("SELECT enc FROM runs2 WHERE user = ? AND h = ?", (user, run_h)).fetchone()
            last = self._unseal(run_key, row["enc"]) if row else None
            since = float(last.decode()) if last else None
            known = self._known("seen2", user, list(by_hash))
            self.db.execute("BEGIN")
            self.db.executemany("INSERT OR REPLACE INTO seen2(user, h, day) VALUES (?, ?, ?)",
                                [(user, h, day) for h in by_hash])
            self.db.execute("INSERT OR REPLACE INTO runs2(user, h, day, enc) VALUES (?, ?, ?, ?)",
                            (user, run_h, day, self._seal(run_key, repr(now).encode())))
            self.db.execute("COMMIT")
        return since, ({k for h, k in by_hash.items() if h not in known} if since is not None else set())

    # --- votes. Every kind lives in likes2 as one opaque 32-byte hash per row: thumbs-up, thumbs-down,
    # a muted query word and a demoted site all look alike, and none can be read back or told apart
    # without guessing the exact user, query and URL (or word, or site) and holding store.key.
    def _flagged(self, label: str, items: dict[bytes, str]) -> set[str]:
        with self.lock:
            return {items[h] for h in self._known("likes2", None, list(items))}

    def _flag(self, h: bytes, on: bool) -> None:
        if on:
            self.db.execute("INSERT OR IGNORE INTO likes2(h) VALUES (?)", (h,))
        else:
            self.db.execute("DELETE FROM likes2 WHERE h = ?", (h,))

    def votes(self, user: str, qkey: str, rkeys: list[str]) -> tuple[set[str], set[str]]:
        """(thumbs-up, thumbs-down) among these results, for this user and query."""
        keys = list(dict.fromkeys(rkeys))
        up = self._flagged("like", {self._mac("like", user, qkey, k): k for k in keys})
        down = self._flagged("dislike", {self._mac("dislike", user, qkey, k): k for k in keys})
        return up, down - up

    def liked(self, user: str, qkey: str, rkeys: list[str]) -> set[str]:
        return self.votes(user, qkey, rkeys)[0]

    def vote(self, user: str, qkey: str, rkey: str, vote: int) -> None:
        """1 = thumbs-up, -1 = thumbs-down, 0 = neither."""
        with self.lock:
            self._flag(self._mac("like", user, qkey, rkey), vote > 0)
            self._flag(self._mac("dislike", user, qkey, rkey), vote < 0)

    def muted(self, user: str, qkey: str, terms: list[str]) -> set[str]:
        """Words of this query the user said results shouldn't focus on."""
        return self._flagged("mute", {self._mac("mute", user, qkey, t): t for t in dict.fromkeys(terms)})

    def mute(self, user: str, qkey: str, term: str, on: bool = True) -> None:
        with self.lock:
            self._flag(self._mac("mute", user, qkey, term), on)

    def demoted(self, user: str, sites: list[str]) -> set[str]:
        """Sites this user marked low quality (applies to every search)."""
        return self._flagged("site", {self._mac("site", user, s): s for s in dict.fromkeys(sites)})

    def demote(self, user: str, site: str, on: bool = True) -> None:
        with self.lock:
            self._flag(self._mac("site", user, site), on)

    def prune_seen(self, max_age: float) -> None:
        cutoff = int((time.time() - max_age) // 86400)
        with self.lock:
            self.db.execute("DELETE FROM seen2 WHERE day < ?", (cutoff,))
            self.db.execute("DELETE FROM runs2 WHERE day < ?", (cutoff,))

    def clear_history(self, user: str) -> None:
        """Search history, suggestions and new-result tracking. Thumbs-ups are kept (they are opaque hashes)."""
        with self.lock:
            self.db.execute("DELETE FROM user_queries WHERE user = ?", (user,))

            self.db.execute("DELETE FROM seen2 WHERE user = ?", (user,))
            self.db.execute("DELETE FROM runs2 WHERE user = ?", (user,))
