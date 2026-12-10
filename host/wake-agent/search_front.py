"""Front door for the Sharxearch web UI.

    tailnet browser -> tailscale serve :8443 -> THIS (127.0.0.1:38471) -> VM orchestrator :38510

* Wakes the search VM on demand, so anyone Tailscale lets in (you, or a friend you shared
  this PC with) can just search; the first request after a sleep waits ~10 s.
* Identifies the visitor with `tailscale whois` on the client IP and tells the orchestrator who
  it is (X-Sharxearch-User / X-Sharxearch-Role). Client-supplied X-Sharxearch-* headers are always replaced.
    owner  - a node of this tailnet owned by the same user as this PC (all your devices)
    member - another user's node inside this tailnet
    guest  - a node shared INTO this tailnet from someone else's (e.g. a friend)
  The orchestrator keeps history per user and forces VPN egress for guests.
* Bound to loopback only: tailscale serve is the only way in from the network.
"""
from __future__ import annotations

import http.client
import json
import logging
import mimetypes
import os
import stat
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, urlsplit

log = logging.getLogger("sharxearch-agent")
CREATE_NO_WINDOW = 0x08000000
HOP = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te", "trailers",
       "transfer-encoding", "upgrade", "proxy-connection"}
MAX_BODY = 12 * 1024 * 1024
WAIT_FOR_VM = 40            # seconds a request may wait for a cold start before getting the "starting" page

STARTING_PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><meta http-equiv="refresh" content="3">
<title>Starting Sharxearch…</title><style>body{margin:0;display:grid;place-items:center;height:100vh;
background:#0e1116;color:#e6e9ee;font:16px system-ui,sans-serif}div{text-align:center}b{color:#4fb3a9}
i{display:inline-block;width:14px;height:14px;border:2px solid #4fb3a9;border-right-color:transparent;
border-radius:50%;animation:s .8s linear infinite;margin-right:10px;vertical-align:-2px}
@keyframes s{to{transform:rotate(360deg)}}</style></head><body><div><h2>Sharx<b>earch</b></h2>
<p><i></i>Starting the search server… this page reloads by itself.</p></div></body></html>"""


class Identity:
    """tailscale whois, cached per IP."""

    def __init__(self, tailscale: str):
        self.ts = tailscale
        self.cache: dict[str, tuple[float, dict]] = {}
        self.lock = threading.Lock()
        self.self_user: str | None = None
        self.suffix: str | None = None

    def _json(self, cmd: str, *args: str) -> dict:
        # flags must precede positional args (`tailscale whois --json <ip>`)
        out = subprocess.run([self.ts, cmd, "--json", *args], capture_output=True, text=True, timeout=10,
                             creationflags=CREATE_NO_WINDOW)
        return json.loads(out.stdout) if out.returncode == 0 and out.stdout.strip() else {}

    def _self(self) -> None:
        if self.self_user is None:
            st = self._json("status")
            me = st.get("Self", {})
            self.self_user = str(me.get("UserID", "")) or None
            dns = me.get("DNSName", "").rstrip(".")
            self.suffix = dns.split(".", 1)[1] if "." in dns else None

    def who(self, ip: str | None) -> dict:
        if not ip or ip in ("127.0.0.1", "::1"):
            return {"role": "owner", "user": "owner", "node": "localhost"}
        now = time.time()
        with self.lock:
            hit = self.cache.get(ip)
            if hit and now - hit[0] < 300:
                return hit[1]
        try:
            self._self()
            w = self._json("whois", ip)
            node, prof = w.get("Node", {}), w.get("UserProfile", {})
            name = node.get("Name", "").rstrip(".")
            in_tailnet = bool(self.suffix) and name.endswith("." + self.suffix) and not node.get("Sharer")
            uid = str(node.get("User", ""))
            if in_tailnet and (uid == self.self_user or node.get("Tags")):
                info = {"role": "owner", "user": "owner"}
            elif in_tailnet:
                info = {"role": "member", "user": prof.get("LoginName") or uid or name}
            else:
                info = {"role": "guest", "user": prof.get("LoginName") or name or ip}
            info["node"] = node.get("ComputedName") or name.split(".")[0]
        except Exception as e:                       # can't tell -> least privilege
            log.warning("whois %s failed: %s", ip, e)
            info = {"role": "guest", "user": f"unknown-{ip}", "node": "?"}
        with self.lock:
            self.cache[ip] = (now, info)
        return info


class FrontHandler(BaseHTTPRequestHandler):
    server_version = "sharxearch"
    sys_version = ""
    protocol_version = "HTTP/1.0"          # close-delimited responses: lets SSE/chat stream straight through
    ctx = None                             # AgentContext
    ident: Identity = None
    pc: "PcService | None" = None
    upstream: tuple[str, int] = ("127.0.0.1", 38510)
    # True behind `tailscale serve` (which sets X-Forwarded-For to the real tailnet client). False on the
    # direct Tailscale-IP listener, where any client could forge that header to pose as another device.
    trust_xff: bool = True

    def log_message(self, fmt, *args):     # no per-request logging (search terms are in URLs)
        pass

    def _client_ip(self) -> str | None:
        xff = self.headers.get("X-Forwarded-For", "") if self.trust_xff else ""
        return xff.split(",")[-1].strip() if xff else self.client_address[0]

    def _ready(self) -> bool:
        vm = self.ctx.vm
        if vm.backend_healthy():
            return True
        vm.wake()                           # idempotent; starts the distro + LM Studio if needed
        deadline = time.time() + WAIT_FOR_VM
        while time.time() < deadline:
            time.sleep(1)
            if vm.backend_healthy():
                return True
        return False

    def _proxy(self):
        path = urlsplit(self.path).path
        if path.startswith("/internal"):
            return self._send(404, b"not found", "text/plain")
        if path.startswith("/pc/"):
            return self._pc(path)
        if path == "/host/dns":
            return self._dns()
        length = int(self.headers.get("Content-Length") or 0)
        if self.headers.get("Transfer-Encoding") or length > MAX_BODY:
            return self._send(413 if length > MAX_BODY else 411, b"bad request body", "text/plain")
        body = self.rfile.read(length) if length else None
        if not self._ready():
            if self.command == "GET" and "text/html" in self.headers.get("Accept", ""):
                return self._send(200, STARTING_PAGE.encode(), "text/html; charset=utf-8")
            return self._send(503, b'{"error":"starting","notices":["The search server is starting; try again in a few seconds."]}',
                              "application/json")
        ip = self._client_ip()
        who = self.ident.who(ip)
        headers = {k: v for k, v in self.headers.items()
                   if k.lower() not in HOP and not k.lower().startswith("x-sharxearch-")
                   and (self.trust_xff or k.lower() not in ("x-forwarded-for", "x-forwarded-proto",
                                                            "tailscale-user-login", "tailscale-user-name"))}
        if not self.trust_xff:
            headers["X-Forwarded-Proto"] = "http"            # plain http on the tailnet IP (WireGuard-encrypted)
        headers.update({"X-Sharxearch-User": who["user"], "X-Sharxearch-Role": who["role"], "X-Forwarded-For": ip or "",
                        "X-Sharxearch-Node": "".join(c for c in str(who.get("node", "")) if c.isalnum() or c in "-._")[:63],
                        "Connection": "close"})
        conn = http.client.HTTPConnection(*self.upstream, timeout=300)
        try:
            conn.request(self.command, self.path, body=body, headers=headers)
            resp = conn.getresponse()
            self.send_response(resp.status, resp.reason)
            for k, v in resp.getheaders():
                if k.lower() not in HOP and k.lower() not in ("server", "date"):
                    self.send_header(k, v)
            self.send_header("Connection", "close")
            self.end_headers()
            while True:
                chunk = resp.read1(65536)
                if not chunk:
                    break
                self.wfile.write(chunk)
                self.wfile.flush()
        except (OSError, http.client.HTTPException) as e:
            log.warning("front proxy error: %s", e)
            try:
                self._send(502, b"search server error", "text/plain")
            except OSError:
                pass
        finally:
            conn.close()
            if path.startswith(("/api/search", "/api/chat")) and self.ctx.lmlogs is not None:
                self.ctx.lmlogs.after_request()          # shred anything LM Studio logged for it

    # ------------------------------------------------------------ tailnet DNS cache (owner only)

    def _dns(self):
        who = self.ident.who(self._client_ip())
        dns = self.ctx.dns
        if who["role"] != "owner" or dns is None:
            return self._send(404, b"not found", "text/plain")
        if self.command == "POST":
            n = int(self.headers.get("Content-Length") or 0)
            try:
                body = json.loads(self.rfile.read(min(n, 1024)) or b"{}")
            except ValueError:
                return self._send(400, b"bad json", "text/plain")
            if "vpn" in body:
                dns.set_vpn(bool(body["vpn"]))
        elif self.command != "GET":
            return self._send(405, b"method not allowed", "text/plain")
        return self._json(dns.status())

    # ------------------------------------------------------------ "My PC" (owner only)

    def _pc(self, path: str):
        who = self.ident.who(self._client_ip())
        if who["role"] != "owner" or self.pc is None:
            return self._send(404, b"not found", "text/plain")      # guests can't even tell it exists
        qs = parse_qs(urlsplit(self.path).query)
        arg = lambda k, d="": (qs.get(k) or [d])[0]
        try:
            if path == "/pc/status" and self.command == "GET":
                return self._json(self.pc.status())
            if path == "/pc/rescan" and self.command == "POST":
                return self._json({"started": self.pc.trigger()})
            if path == "/pc/search" and self.command == "GET":
                return self._json(self.pc.search(arg("q")[:300], ai=arg("ai") == "1"))
            if path == "/pc/file" and self.command in ("GET", "HEAD"):
                return self._pc_file(arg("id"))
            if path == "/pc/ask" and self.command == "POST":
                n = int(self.headers.get("Content-Length") or 0)
                q = json.loads(self.rfile.read(min(n, 8192)) or b"{}").get("q", "")[:500]
                return self._pc_ask(q)
        except Exception as e:
            log.warning("pc %s failed: %s", path, e)
            return self._json({"error": type(e).__name__}, 500)
        return self._send(404, b"not found", "text/plain")

    OPT_KINDS = {"dupes", "large", "backups", "apply", "undo", "compress", "purge", "auto", "broken", "installers",
                 "programs", "oldos", "merge", "delete_oldos", "folders", "relocate", "restart_explorer", "block_kfm",
                 "assess", "winget_update", "batch"}

    def _opt(self, what: str, arg):
        opt = self.pc.optimizer()
        body = {}
        if self.command == "POST":
            n = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(min(n, 8 << 20)) or b"{}")
        if what == "drives":
            import optimizer as so
            return self._json({"drives": so.drives(), "quarantine": opt.quarantine_usage(), "groups": list(so.GROUPS),
                               "settings": so.settings(),
                               "seven_zip": bool(so.SEVEN_ZIP), "index": self.pc.status(),
                               "protected": so.protected_patterns()})
        if what == "exclude" and self.command == "POST":
            import optimizer as so
            return self._json({"items": so.set_excluded(body.get("category", ""), str(body.get("path", "")),
                                                        bool(body.get("on", True)))})
        if what == "excludes":
            import optimizer as so
            return self._json({"items": so.settings().get("exclude", {}).get(arg("category"), [])})
        if what == "last":
            return self._json(opt.last.get(arg("kind")) or {})
        if what == "reveal" and self.command == "POST":
            p = os.path.abspath(str(body.get("path", "")))
            if not os.path.exists(p):
                return self._json({"error": "not found"}, 404)
            import subprocess
            subprocess.Popen(["explorer.exe", "/select,", p])      # opens the folder with the item selected
            return self._json({"ok": True})
        if what == "settings":
            import optimizer as so
            if self.command == "POST":
                return self._json(so.save_settings(**{k: v for k, v in body.items() if k == "keep_local"}))
            return self._json(so.settings())
        if what == "job" and self.command == "POST":
            kind = body.get("kind")
            if kind not in self.OPT_KINDS:
                return self._json({"error": "unknown job"}, 400)
            params = {("drives_" if k == "drives" else k): v for k, v in (body.get("params") or {}).items()
                      if k not in ("job", "self")}
            for sub in ("dupes", "large"):               # auto-mode nests analysis params
                if isinstance(params.get(sub), dict):
                    params[sub] = {("drives_" if k == "drives" else k): v for k, v in params[sub].items()
                                   if k not in ("job", "self")}
            return self._json({"id": opt.submit(kind, params).id})
        if what == "job":
            j = opt.jobs.get(arg("id"))
            return self._json(j.view() if j else {"error": "no such job"}, 200 if j else 404)
        if what == "cancel" and self.command == "POST":
            j = opt.jobs.get(body.get("id", ""))
            if j:
                j.cancel = True
            return self._json({"ok": bool(j)})
        if what == "runs":
            return self._json({"runs": opt.runs()})
        if what == "run":
            import optimizer as so
            db = so.odb()
            return self._json({"ops": [dict(r) for r in db.execute("SELECT * FROM journal WHERE run=? ORDER BY seq",
                                                                    (arg("id"),))]})
        return self._send(404, b"not found", "text/plain")

    def _json(self, obj, code: int = 200):
        self._send(code, json.dumps(obj).encode(), "application/json")

    def _pc_file(self, fid: str):
        p = self.pc.path_for(fid)
        if not p:
            return self._send(404, b"file not in index (or moved)", "text/plain")
        size = os.path.getsize(p)
        name = os.path.basename(p)
        self.send_response(200)
        self.send_header("Content-Type", mimetypes.guess_type(name)[0] or "application/octet-stream")
        self.send_header("Content-Length", str(size))
        self.send_header("Content-Disposition", "attachment; filename*=UTF-8''" + quote(name))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        if self.command == "HEAD":
            return
        log.info("pc download: %s (%d bytes)", name, size)
        with open(p, "rb") as f:
            while chunk := f.read(1 << 20):
                self.wfile.write(chunk)

    def _pc_ask(self, q: str):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()

        def ev(name, data):
            self.wfile.write(f"event: {name}\ndata: {json.dumps(data)}\n\n".encode())
            self.wfile.flush()
        res = self.pc.search(q, ai=True)
        hits = [r for r in res["results"] if r["has_text"]][:8] or res["results"][:8]
        ev("sources", [{"id": r["id"], "name": r["name"], "path": r["path"]} for r in hits])
        try:
            for piece in self.pc.answer(q, hits, res.get("plan", {}).get("keywords") or [q]):
                ev("delta", piece)
        except Exception as e:
            ev("error", f"The local model isn't reachable ({type(e).__name__}). Is LM Studio running?")
        ev("done", "")

    def _send(self, code: int, body: bytes, ctype: str):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    do_GET = do_POST = do_DELETE = do_PUT = do_HEAD = _proxy


HERE = os.path.dirname(os.path.abspath(__file__))
OPT_STATIC = {"/": ("optimizer.html", "text/html; charset=utf-8"),
              "/favicon.ico": ("optimizer.ico", "image/x-icon"),
              "/icon.png": ("optimizer-256.png", "image/png")}


class OptimizerHandler(FrontHandler):
    """The file optimizer UI, on its own 127.0.0.1-only port that tailscale serve doesn't expose: it moves
    files around, so it is reachable only from this PC (or over TeamViewer). Host/Origin checks stop other
    web pages (DNS rebinding, cross-site POSTs) from driving it."""
    port = 38472

    def _local(self) -> None:
        ok_hosts = {f"127.0.0.1:{self.port}", f"localhost:{self.port}"}
        if self.headers.get("Host", "") not in ok_hosts or self.client_address[0] != "127.0.0.1":
            return self._send(403, b"forbidden", "text/plain")
        origin = self.headers.get("Origin")
        if self.command != "GET" and origin not in (None, *(f"http://{h}" for h in ok_hosts)):
            return self._send(403, b"forbidden", "text/plain")
        if self.pc is None:
            return self._send(503, b"My PC index is disabled", "text/plain")
        u = urlsplit(self.path)
        qs = parse_qs(u.query)
        arg = lambda k, d="": (qs.get(k) or [d])[0]
        try:
            if u.path in OPT_STATIC and self.command == "GET":
                name, ctype = OPT_STATIC[u.path]
                with open(os.path.join(HERE, name), "rb") as f:
                    return self._send(200, f.read(), ctype)
            if u.path.startswith("/opt/"):
                return self._opt(u.path[len("/opt/"):], arg)
        except FileNotFoundError:
            pass
        except Exception as e:
            log.warning("optimizer %s failed: %s", u.path, e)
            return self._json({"error": type(e).__name__}, 500)
        return self._send(404, b"not found", "text/plain")

    do_GET = do_POST = _local
    do_DELETE = do_PUT = do_HEAD = lambda self: self._send(405, b"method not allowed", "text/plain")


class PcService:
    """Owner-only search over the local file index (file_index.py), with the local model
    planning queries and answering from file contents. Also schedules the indexer."""

    def __init__(self, cfg: dict):
        import file_index as pcindex
        self.ix = pcindex
        self.cfg = cfg
        self.proc: subprocess.Popen | None = None
        self.lock = threading.Lock()
        self.plans: dict[str, dict] = {}
        u = urlsplit(cfg.get("lms_url", "http://127.0.0.1:1234"))
        self.lms = (u.hostname, u.port or 1234)
        self._model = cfg.get("pc_model", "")
        threading.Thread(target=self._schedule, name="pcindex", daemon=True).start()

    # -- indexer
    def _schedule(self):
        time.sleep(180)                                   # let the PC settle after logon
        while True:
            self.trigger()
            time.sleep(float(self.cfg.get("pc_index_hours", 6)) * 3600)

    def trigger(self) -> bool:
        with self.lock:
            if self.ix.scan_running():
                return False
            script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "file_index.py")
            args = dict(stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, close_fds=True)
            # detached + out of the agent's job object, so restarting the agent doesn't kill a long scan
            for flags in (CREATE_NO_WINDOW | 0x00004000 | 0x00000008 | 0x01000000,   # +DETACHED +BREAKAWAY_FROM_JOB
                          CREATE_NO_WINDOW | 0x00004000 | 0x00000008):
                try:
                    self.proc = subprocess.Popen([sys.executable, script, "scan"], creationflags=flags, **args)
                    break
                except OSError:
                    continue
            log.info("pc index scan started")
            return True

    def status(self) -> dict:
        st = self.ix.status()
        st["running"] = self.ix.scan_running()
        if st.get("state") == "scanning" and not st["running"]:
            st["state"] = "interrupted"                  # resumes (incrementally) on the next scheduled pass
        return st

    @property
    def model(self) -> str:
        """The configured model, or the first chat model the AI server offers."""
        if not self._model:
            conn = http.client.HTTPConnection(*self.lms, timeout=10)
            try:
                conn.request("GET", "/v1/models")
                ids = [m["id"] for m in json.loads(conn.getresponse().read()).get("data", [])]
            finally:
                conn.close()
            ids = [i for i in ids if "embed" not in i.lower()]
            if not ids:
                raise RuntimeError("the AI server has no models")
            self._model = ids[0]
        return self._model

    # -- search
    def _llm(self, messages: list, max_tokens: int, schema: dict | None = None, stream: bool = False):
        body = {"model": self.model, "ttl": 300, "temperature": 0.2, "max_tokens": max_tokens,
                "messages": messages, "stream": stream}
        if schema:
            body["response_format"] = {"type": "json_schema", "json_schema": {"name": "out", "strict": True, "schema": schema}}
        conn = http.client.HTTPConnection(*self.lms, timeout=180)
        conn.request("POST", "/v1/chat/completions", json.dumps(body), {"Content-Type": "application/json"})
        return conn, conn.getresponse()

    def plan(self, q: str) -> dict:
        if q in self.plans:
            return self.plans[q]
        schema = {"type": "object", "additionalProperties": False,
                  "required": ["keywords", "extensions", "modified_after", "modified_before", "path_contains"],
                  "properties": {"keywords": {"type": "array", "items": {"type": "string"}},
                                 "extensions": {"type": "array", "items": {"type": "string"}},
                                 "modified_after": {"type": "string"}, "modified_before": {"type": "string"},
                                 "path_contains": {"type": "string"}}}
        today = time.strftime("%Y-%m-%d")
        conn, r = self._llm([
            {"role": "system", "content": "Turn a request to find files on the user's Windows PC into search parameters. "
             "keywords: separate array items, each ONE word likely to appear in the file's name or text (subject words "
             "and obvious synonyms), at most 8; leave it empty if the request only describes a file type, date or "
             "folder (e.g. 'spreadsheets from this year'); never use generic words like file, document, spreadsheet. "
             "extensions: only if the request implies a type (photos -> jpg, jpeg, png, heic; spreadsheet -> xlsx, xls, csv; "
             "document -> pdf, docx, doc, txt; video -> mp4, mkv, mov), else empty. modified_after/modified_before: "
             f"YYYY-MM-DD only if the request states a time (today is {today}), else empty. path_contains: a folder "
             "name only if the user names one, else empty."},
            {"role": "user", "content": q}], 1500, schema)
        try:
            raw = json.loads(r.read())["choices"][0]["message"]["content"]
        finally:
            conn.close()
        raw = raw.split("</think>")[-1]
        plan = json.loads(raw[raw.find("{"): raw.rfind("}") + 1])
        self.plans[q] = plan
        return plan

    _opt = None

    def optimizer(self):
        if self._opt is None:
            import optimizer as so
            self._opt = so.Optimizer(ai=self.ai_json)
        return self._opt

    def ai_json(self, messages: list, max_tokens: int, schema: dict) -> dict:
        conn, r = self._llm(messages, max_tokens, schema)
        try:
            raw = json.loads(r.read())["choices"][0]["message"]["content"]
        finally:
            conn.close()
        raw = raw.split("</think>")[-1]
        return json.loads(raw[raw.find("{"): raw.rfind("}") + 1])

    @staticmethod
    def _date(s: str) -> float | None:
        try:
            return time.mktime(time.strptime(s.strip(), "%Y-%m-%d")) if s and s.strip() else None
        except ValueError:
            return None

    def search(self, q: str, ai: bool = False) -> dict:
        q = q.strip()
        if not q:
            return {"results": [], "status": self.status()}
        db = self.ix.connect(readonly=True)
        try:
            plan, notice = None, None
            if ai:
                try:
                    plan = self.plan(q)
                except Exception as e:
                    notice = f"AI assist unavailable ({type(e).__name__}); plain search used."
            rows = []
            if plan:
                exts = plan.get("extensions") or None
                after, before = self._date(plan.get("modified_after", "")), self._date(plan.get("modified_before", ""))
                where = plan.get("path_contains", "")
                if plan.get("keywords"):
                    rows = self.ix.search(db, plan["keywords"], exts, after, before, where)
                if len(rows) < 15 and (exts or after or before or where):
                    # "spreadsheets from this year": the type/date matters more than any keyword
                    seen = {r["id"] for r in rows}
                    rows += [r for r in self.ix.filtered(db, exts, after, before, where) if r["id"] not in seen]
            if not rows:
                rows = self.ix.search(db, [q])
        finally:
            db.close()
        out = [{k: r[k] for k in ("id", "name", "dir", "path", "ext", "size", "mtime", "has_text", "problem")}
               | {"snip": (r["snip"] or "").replace("\n", " ")[:300]} for r in rows]
        res = {"results": out, "plan": plan or {}, "status": self.status()}
        if notice:
            res["notice"] = notice
        return res

    def answer(self, q: str, hits: list[dict], words: list[str]):
        db = self.ix.connect(readonly=True)
        try:
            parts, deep = [], 0
            for i, h in enumerate(hits):
                text = ""
                if (h.get("problem") or "").startswith("broken|"):
                    continue                             # flagged corrupt: don't feed garbage to the model
                if h.get("ext") == "pdf" and deep < 3:
                    # the index only holds a PDF's first pages; read further now that it looks relevant
                    deep += 1
                    full = self.ix.extract_pdf(h["path"], limit=60000, pages=40, timeout=25)
                    low = full.lower()
                    pos = min((p for w in words for p in [low.find(w.lower())] if p >= 0), default=0)
                    text = full[max(0, pos - 500): max(0, pos - 500) + 2500]
                text = text or self.ix.body_excerpt(db, h["id"], words)
                parts.append(f"[{i + 1}] {h['path']} (modified {time.strftime('%Y-%m-%d', time.localtime(h['mtime']))})\n"
                             + text)
            ctx = "\n\n".join(parts)
        finally:
            db.close()
        conn, r = self._llm([
            {"role": "system", "content": "You help the user find and understand files on their own PC. Answer from the "
             "file excerpts below, citing them as [n]. If they don't contain the answer, say which files look most "
             "relevant and why. Be concise.\n\n" + ctx},
            {"role": "user", "content": q}], 3000, stream=True)
        try:
            for line in r:
                line = line.decode("utf-8", "ignore").strip()
                if not line.startswith("data:") or line == "data: [DONE]":
                    continue
                try:
                    delta = json.loads(line[5:])["choices"][0].get("delta", {}).get("content")
                except (ValueError, KeyError, IndexError):
                    continue
                if delta:
                    yield delta
        finally:
            conn.close()

    def path_for(self, fid: str) -> str | None:
        """Only files that are in the index, still exist, and aren't in an excluded location."""
        if not fid.isdigit():
            return None
        db = self.ix.connect(readonly=True)
        try:
            row = db.execute("SELECT path FROM files WHERE id = ?", (int(fid),)).fetchone()
        finally:
            db.close()
        if not row:
            return None
        p = row["path"]
        conf = self.ix.load_conf()
        if self.ix.excluded(p.lower(), [e.lower().rstrip("\\") for e in conf["exclude"]]):
            return None
        try:
            st = os.stat(p, follow_symlinks=False)
        except OSError:
            return None
        if not stat.S_ISREG(st.st_mode) or getattr(st, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            return None
        return p


def start_front_direct(front: ThreadingHTTPServer, host: str, port: int) -> ThreadingHTTPServer:
    """The same front door on the Tailscale IP itself (http://100.x.y.z:port/), for devices that can't
    resolve the MagicDNS name. Firewall: install.ps1 allows this port from 100.64.0.0/10 only."""
    handler = type("DirectFront", (front.RequestHandlerClass,), {"trust_xff": False})
    srv = ThreadingHTTPServer((host, port), handler)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, name=f"front-{host}", daemon=True).start()
    log.info("search front door also on http://%s:%s/", host, port)
    return srv


def start_front(ctx, port: int, orchestrator_url: str, tailscale: str, cfg: dict | None = None) -> ThreadingHTTPServer:
    u = urlsplit(orchestrator_url)
    pc = None
    if cfg is None or cfg.get("pc_search", True):
        try:
            pc = PcService(cfg or {})
        except Exception as e:
            log.warning("My PC search disabled: %s", e)
    handler = type("BoundFront", (FrontHandler,), {"ctx": ctx, "ident": Identity(tailscale), "pc": pc,
                                                   "upstream": (u.hostname, u.port or 80)})
    srv = ThreadingHTTPServer(("127.0.0.1", port), handler)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, name="front", daemon=True).start()
    log.info("search front door on 127.0.0.1:%s", port)
    if pc is not None:
        try:
            oport = int((cfg or {}).get("optimizer_port", OptimizerHandler.port))
            oh = type("BoundOptimizer", (OptimizerHandler,), {"ctx": ctx, "pc": pc, "port": oport})
            osrv = ThreadingHTTPServer(("127.0.0.1", oport), oh)
            osrv.daemon_threads = True
            threading.Thread(target=osrv.serve_forever, name="optimizer-ui", daemon=True).start()
            log.info("file optimizer (local only) on http://127.0.0.1:%s/", oport)
        except OSError as e:
            log.warning("file optimizer UI not started: %s", e)
    return srv
