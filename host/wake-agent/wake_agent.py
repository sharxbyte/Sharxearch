"""Sharxearch host wake agent.

Runs on the Windows host (as the logged-in user, because WSL distros are per-user).
It exposes exactly two signed endpoints on a reserved port:

    POST /v1/wake    -> start the search VM (WSL distro) + LM Studio server if needed
    GET  /v1/status  -> report whether the VM / search backend is up

Nothing else is accepted. Every request must carry an HMAC-SHA256 signature made
with a per-device key (see `add-device`). Requests are also time-boxed (+-60 s),
nonce-checked (no replays), rate-limited per source IP, and optionally restricted
to specific Tailscale node names via `tailscale whois`.

The agent also owns the VM's lifetime: once the orchestrator reports it has been
idle for `idle_shutdown_minutes`, the distro is terminated so WSL can hand all
CPU / RAM back to Windows.

Standard library only (Python 3.11+).
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import json
import logging
import logging.handlers
import os
import secrets
import subprocess
import sys
import threading
import time
import urllib.request
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

# Installed as <app folder>\agent\wake_agent.py. Set for the index and its scan process as well.
if not os.environ.get("SHARXEARCH_HOME") and (Path(__file__).resolve().parents[1] / "agent.json").exists():
    os.environ["SHARXEARCH_HOME"] = str(Path(__file__).resolve().parents[1])
APP_DIR = Path(os.environ.get("SHARXEARCH_HOME") or Path(os.environ.get("LOCALAPPDATA", Path.home())) / "Sharxearch")
CONFIG_PATH = APP_DIR / "agent.json"
DEVICES_PATH = APP_DIR / "devices.json"
LOG_PATH = APP_DIR / "logs" / "agent.log"

DEFAULT_CONFIG = {
    "listen_port": 38470,
    "front_port": 38471,            # search UI front door; `tailscale serve` points here (0 = off)
    "front_ip_port": 38473,         # same front door directly on the Tailscale IP, no DNS needed (0 = off)
    "dns_port": 53,                 # tailnet DNS cache on the Tailscale IP (0 = off); see dns_cache.py
    "vpn_socks": "127.0.0.1:38521", # the search VM's VPN SOCKS proxy ("DNS through VPN")
    "pc_search": True,              # index this PC's files: My PC tab (owner only) and File Optimizer
    "pc_index_hours": 6,            # rescan for changed files this often
    "lms_url": "http://127.0.0.1:1234",
    "pc_model": "",                 # AI for My PC and the optimizer; empty = whatever the AI server offers first
    "dns_vpn_resolver": "10.2.0.1", # the VPN provider's resolver (install-vpn-config.ps1 sets it)
    "lmstudio_logs_off": True,      # keep LM Studio's server logging off and shred its log files
    "bind_loopback": True,         # local Windows browser
    "bind_tailscale": True,         # Android / other tailnet devices
    "distro": "sharxearch",
    "orchestrator_url": "http://127.0.0.1:38510",
    "idle_shutdown_minutes": 30,
    "boot_grace_minutes": 5,        # don't idle-kill a VM that is still booting
    "start_lmstudio": True,
    "lms_path": str(Path.home() / ".lmstudio" / "bin" / "lms.exe"),
    "tailscale_path": r"C:\Program Files\Tailscale\tailscale.exe",
    "allowed_tailscale_nodes": [],  # e.g. ["my-pc", "pixel-9"]; empty = any node holding a device key
    "clock_skew_seconds": 60,
    "rate_limit_per_minute": 20,
    "ban_after_failures": 10,
    "ban_minutes": 15,
}

CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0
log = logging.getLogger("sharxearch-agent")


# --------------------------------------------------------------------------- config

def _atomic_write(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def load_config() -> dict:
    cfg = dict(DEFAULT_CONFIG)
    if CONFIG_PATH.exists():
        cfg.update(json.loads(CONFIG_PATH.read_text(encoding="utf-8-sig")))
    else:
        _atomic_write(CONFIG_PATH, cfg)
    return cfg


def load_devices() -> dict[str, dict]:
    if not DEVICES_PATH.exists():
        return {}
    return json.loads(DEVICES_PATH.read_text(encoding="utf-8-sig")).get("devices", {})


SCOPES = ("search", "remote")


def device_scopes(entry: dict) -> list[str]:
    """Keys issued before scopes existed are search-only."""
    return list(entry.get("scopes") or ["search"])


def save_devices(devices: dict[str, dict]) -> None:
    _atomic_write(DEVICES_PATH, {"devices": devices})


# --------------------------------------------------------------------------- auth

def canonical(method: str, path: str, ts: str, nonce: str, device: str) -> bytes:
    return f"{method.upper()}\n{path}\n{ts}\n{nonce}\n{device}".encode()


def sign(key_b64: str, method: str, path: str, ts: str, nonce: str, device: str) -> str:
    key = base64.urlsafe_b64decode(key_b64 + "=" * (-len(key_b64) % 4))
    return hmac.new(key, canonical(method, path, ts, nonce, device), hashlib.sha256).hexdigest()


class Guard:
    """Nonce replay cache, per-IP rate limit and failure ban."""

    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.lock = threading.Lock()
        self.nonces: dict[str, float] = {}
        self.hits: dict[str, deque] = {}
        self.failures: dict[str, int] = {}
        self.banned_until: dict[str, float] = {}

    def allow_ip(self, ip: str) -> bool:
        now = time.time()
        with self.lock:
            if self.banned_until.get(ip, 0) > now:
                return False
            q = self.hits.setdefault(ip, deque())
            while q and q[0] < now - 60:
                q.popleft()
            if len(q) >= self.cfg["rate_limit_per_minute"]:
                return False
            q.append(now)
            return True

    def fail(self, ip: str) -> None:
        with self.lock:
            n = self.failures.get(ip, 0) + 1
            self.failures[ip] = n
            if n >= self.cfg["ban_after_failures"]:
                self.banned_until[ip] = time.time() + self.cfg["ban_minutes"] * 60
                self.failures[ip] = 0
                log.warning("banning %s for %s min after repeated auth failures", ip, self.cfg["ban_minutes"])

    def succeed(self, ip: str) -> None:
        with self.lock:
            self.failures.pop(ip, None)

    def use_nonce(self, nonce: str) -> bool:
        now = time.time()
        ttl = self.cfg["clock_skew_seconds"] * 2 + 5
        with self.lock:
            for n, t in list(self.nonces.items()):
                if t < now - ttl:
                    del self.nonces[n]
            if nonce in self.nonces:
                return False
            self.nonces[nonce] = now
            return True


# --------------------------------------------------------------------------- VM control

class VMManager:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.lock = threading.Lock()
        self.keepalive: subprocess.Popen | None = None
        self.started_at = 0.0
        self.we_started_lms = False
        self.last_wake = 0.0
        self.vpn_dns_last_used = None           # set by run_agent when the DNS cache runs

    # -- WSL helpers
    def _wsl(self, *args: str, timeout: float = 60) -> str:
        out = subprocess.run(["wsl.exe", *args], capture_output=True, timeout=timeout,
                             creationflags=CREATE_NO_WINDOW)
        raw = out.stdout
        # wsl.exe's own messages are UTF-16LE; commands run inside the distro are UTF-8.
        if raw[:2] == b"\xff\xfe" or (len(raw) > 1 and raw[1:2] == b"\x00"):
            return raw.decode("utf-16-le", errors="ignore")
        return raw.decode("utf-8", errors="ignore")

    def distro_running(self) -> bool:
        try:
            names = self._wsl("--list", "--running", "--quiet", timeout=15).split()
        except Exception:
            return False
        return self.cfg["distro"] in [n.strip("\x00").strip() for n in names]

    def backend_healthy(self) -> bool:
        try:
            with urllib.request.urlopen(self.cfg["orchestrator_url"] + "/healthz", timeout=2) as r:
                return r.status == 200
        except Exception:
            return False

    def backend_idle_seconds(self) -> float | None:
        try:
            with urllib.request.urlopen(self.cfg["orchestrator_url"] + "/internal/idle", timeout=3) as r:
                return float(json.loads(r.read())["idle_seconds"])
        except Exception:
            return None

    # -- actions
    def wake(self) -> dict:
        with self.lock:
            self.last_wake = time.time()
            if self.keepalive is None or self.keepalive.poll() is not None:
                log.info("waking distro %s", self.cfg["distro"])
                # A live wsl.exe client keeps the distro (and its systemd services) running.
                self.keepalive = subprocess.Popen(
                    ["wsl.exe", "-d", self.cfg["distro"], "-u", "root", "--exec",
                     "/usr/local/sbin/sharxearch-keepalive"],
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    creationflags=CREATE_NO_WINDOW)
                self.started_at = time.time()
            if self.cfg["start_lmstudio"]:
                self._ensure_lmstudio()
        return self.status()

    def _ensure_lmstudio(self) -> None:
        lms = self.cfg["lms_path"]
        if not Path(lms).exists():
            return
        try:
            st = subprocess.run([lms, "server", "status"], capture_output=True, text=True, timeout=15,
                                creationflags=CREATE_NO_WINDOW)
            if "running" in (st.stdout + st.stderr).lower() and "not running" not in (st.stdout + st.stderr).lower():
                return
            log.info("starting LM Studio server")
            subprocess.Popen([lms, "server", "start"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             creationflags=CREATE_NO_WINDOW)
            self.we_started_lms = True
        except Exception as e:
            log.warning("could not start LM Studio: %s", e)

    def shutdown(self, reason: str) -> None:
        with self.lock:
            log.info("shutting down distro %s (%s)", self.cfg["distro"], reason)
            try:
                self._wsl("-d", self.cfg["distro"], "-u", "root", "--exec", "systemctl", "stop",
                          "sharxearch-orchestrator.service", "docker.service", timeout=60)
            except Exception:
                pass
            try:
                self._wsl("--terminate", self.cfg["distro"], timeout=60)
            except Exception as e:
                log.warning("terminate failed: %s", e)
            if self.keepalive and self.keepalive.poll() is None:
                self.keepalive.kill()
            self.keepalive = None
            if self.we_started_lms and Path(self.cfg["lms_path"]).exists():
                subprocess.run([self.cfg["lms_path"], "server", "stop"], capture_output=True, timeout=30,
                               creationflags=CREATE_NO_WINDOW)
                self.we_started_lms = False

    def status(self) -> dict:
        running = self.distro_running()
        healthy = running and self.backend_healthy()
        return {"vm": "running" if running else "stopped",
                "search": "ready" if healthy else ("starting" if running else "down")}

    def idle_loop(self, stop: threading.Event) -> None:
        limit = self.cfg["idle_shutdown_minutes"] * 60
        grace = self.cfg["boot_grace_minutes"] * 60
        while not stop.wait(60):
            if self.keepalive is None:          # only manage VMs this agent started
                continue
            if self.keepalive.poll() is not None:
                log.info("keepalive exited; distro was stopped externally")
                self.keepalive = None
                continue
            since_wake = time.time() - max(self.started_at, self.last_wake)
            idle = self.backend_idle_seconds()
            if idle is None:
                idle = since_wake if since_wake > grace else 0
            idle = min(idle, since_wake)        # a fresh wake counts as activity
            if self.vpn_dns_last_used:          # "DNS through VPN" needs the VM's tunnel
                idle = min(idle, time.time() - self.vpn_dns_last_used())
            if idle >= limit:
                self.shutdown(f"idle {int(idle)}s")


# --------------------------------------------------------------------------- TeamViewer (WakeRemote)

class RemoteManager:
    """Make sure TeamViewer is running so the PC can be reached for remote access.
    Takes no parameters from clients: the only thing it can ever do is start TeamViewer."""

    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.lock = threading.Lock()
        self._net: tuple[float, bool] = (0.0, False)

    def _run(self, *args: str, timeout: float = 15) -> str:
        try:
            out = subprocess.run(list(args), capture_output=True, timeout=timeout, creationflags=CREATE_NO_WINDOW)
            return out.stdout.decode("utf-8", errors="ignore")
        except Exception:
            return ""

    def exe_path(self) -> str | None:
        if os.name == "nt":
            import winreg
            for key in (r"SOFTWARE\TeamViewer", r"SOFTWARE\WOW6432Node\TeamViewer"):
                try:
                    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, key) as k:
                        d = winreg.QueryValueEx(k, "InstallationDirectory")[0]
                        if Path(d, "TeamViewer.exe").exists():
                            return str(Path(d, "TeamViewer.exe"))
                except OSError:
                    pass
        p = Path(self.cfg.get("teamviewer_path") or r"C:\Program Files\TeamViewer\TeamViewer.exe")
        return str(p) if p.exists() else None

    def service_state(self) -> str:
        out = self._run("sc.exe", "query", "TeamViewer")
        if "RUNNING" in out:
            return "running"
        if "STOPPED" in out or "PENDING" in out:
            return "stopped" if "STOPPED" in out else "starting"
        return "missing"

    def app_running(self) -> bool:
        out = self._run("tasklist.exe", "/FI", "IMAGENAME eq TeamViewer.exe", "/FO", "CSV", "/NH")
        return "teamviewer.exe" in out.lower()

    def internet(self) -> bool:
        now = time.time()
        if now - self._net[0] < 15:
            return self._net[1]
        ok = False
        for host, port in (("9.9.9.9", 443), ("149.112.112.112", 443)):
            try:
                import socket
                with socket.create_connection((host, port), timeout=3):
                    ok = True
                    break
            except OSError:
                continue
        self._net = (now, ok)
        return ok

    def status(self) -> dict:
        svc = self.service_state()
        return {"host": "online", "internet": self.internet(),
                "teamviewer": {"installed": self.exe_path() is not None, "service": svc, "app": self.app_running()}}

    def wake(self) -> dict:
        with self.lock:
            errors = []
            if self.service_state() == "stopped":
                out = self._run("sc.exe", "start", "TeamViewer")
                if "FAILED" in out:
                    errors.append("cannot start TeamViewer service (needs the one-time permission step)")
            if not self.app_running():
                exe = self.exe_path()
                if exe is None:
                    errors.append("TeamViewer is not installed")
                else:
                    log.info("starting TeamViewer")
                    subprocess.Popen([exe], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                     stderr=subprocess.DEVNULL, close_fds=True,
                                     creationflags=0x00000008 | 0x00000200 if os.name == "nt" else 0)  # detached
                    for _ in range(20):
                        if self.app_running():
                            break
                        time.sleep(0.5)
        st = self.status()
        if errors:
            st["errors"] = errors
        return st

    def close(self) -> dict:
        """Close the TeamViewer app window/tray process (phase 5). The TeamViewer service is left
        alone, so a later wake is quick and unattended access keeps working if configured."""
        with self.lock:
            if self.app_running():
                log.info("closing TeamViewer")
                self._run("taskkill.exe", "/IM", "TeamViewer.exe")          # polite close first
                for _ in range(10):
                    if not self.app_running():
                        break
                    time.sleep(0.5)
                else:
                    self._run("taskkill.exe", "/F", "/IM", "TeamViewer.exe")  # it minimises to tray instead
                    time.sleep(1)
        st = self.status()
        if st["teamviewer"]["app"]:
            st["errors"] = ["TeamViewer did not close (it may be running elevated)"]
        return st


# --------------------------------------------------------------------------- HTTP

class Handler(BaseHTTPRequestHandler):
    server_version = "sharxearch"
    sys_version = ""
    ctx: "AgentContext"

    def log_message(self, fmt, *args):  # route to our logger, not stderr
        log.debug("%s %s", self.client_address[0], fmt % args)

    def _reply(self, code: int, body: dict | None = None) -> None:
        data = json.dumps(body or {}).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _authorized(self, scope: str) -> bool:
        ctx, ip = self.ctx, self.client_address[0]
        if not ctx.guard.allow_ip(ip):
            self._reply(429)
            return False
        if int(self.headers.get("Content-Length") or 0) > 0:
            ctx.guard.fail(ip); self._reply(400); return False
        device = self.headers.get("X-Sharxearch-Device", "")
        ts = self.headers.get("X-Sharxearch-Ts", "")
        nonce = self.headers.get("X-Sharxearch-Nonce", "")
        sig = self.headers.get("X-Sharxearch-Sig", "")
        entry = load_devices().get(device)
        ok = bool(entry and entry.get("enabled", True) and ts.isdigit() and 16 <= len(nonce) <= 64)
        if ok:
            ok = abs(time.time() - int(ts)) <= ctx.cfg["clock_skew_seconds"]
        if ok:
            expected = sign(entry["key"], self.command, self.path, ts, nonce, device)
            ok = hmac.compare_digest(expected, sig)
        if ok:   # least privilege: a key only works for the endpoints its scopes allow
            ok = scope in device_scopes(entry)
        if ok:
            ok = ctx.guard.use_nonce(nonce)
        if ok and ctx.cfg["allowed_tailscale_nodes"] and ip not in ("127.0.0.1", "::1"):
            ok = ctx.node_allowed(ip)
        if not ok:
            ctx.guard.fail(ip)
            log.info("rejected request from %s (device=%r path=%s)", ip, device[:32], self.path[:64])
            self._reply(401)
            return False
        ctx.guard.succeed(ip)
        return True

    # (method, path) -> (required scope, action). Nothing else exists; no endpoint takes arguments.
    ROUTES = {
        ("POST", "/v1/wake"): ("search", lambda ctx: ctx.vm.wake()),
        ("GET", "/v1/status"): ("search", lambda ctx: ctx.vm.status()),
        ("POST", "/v1/remote/wake"): ("remote", lambda ctx: ctx.remote.wake()),
        ("GET", "/v1/remote/status"): ("remote", lambda ctx: ctx.remote.status()),
        ("POST", "/v1/remote/close"): ("remote", lambda ctx: ctx.remote.close()),
    }

    def _route(self):
        route = self.ROUTES.get((self.command, self.path))
        if route is None:
            return self._reply(404)
        scope, action = route
        if self._authorized(scope):
            if self.command == "POST":
                log.info("%s from %s (%s)", self.path, self.client_address[0], self.headers.get("X-Sharxearch-Device"))
            self._reply(200, action(self.ctx))

    do_POST = do_GET = _route

    def _reject(self):
        self._reply(405)

    do_PUT = do_DELETE = do_PATCH = do_HEAD = do_OPTIONS = _reject


class AgentContext:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.guard = Guard(cfg)
        self.vm = VMManager(cfg)
        self.remote = RemoteManager(cfg)
        self.dns = None                         # dns_cache.Resolver, when dns_port is set
        self.lmlogs = None                      # lmstudio_logs.LmLogGuard, when lmstudio_logs_off is set

    def tailscale_ip(self) -> str | None:
        ts = self.cfg["tailscale_path"]
        if not Path(ts).exists():
            return None
        try:
            out = subprocess.run([ts, "ip", "-4"], capture_output=True, text=True, timeout=10,
                                 creationflags=CREATE_NO_WINDOW)
            ip = out.stdout.strip().splitlines()[0].strip() if out.returncode == 0 and out.stdout.strip() else None
            return ip if ip and ip.startswith("100.") else None
        except Exception:
            return None

    def node_allowed(self, ip: str) -> bool:
        try:
            out = subprocess.run([self.cfg["tailscale_path"], "whois", "--json", ip], capture_output=True,
                                 text=True, timeout=10, creationflags=CREATE_NO_WINDOW)
            node = json.loads(out.stdout).get("Node", {})
            names = {node.get("ComputedName", ""), node.get("Hostinfo", {}).get("Hostname", ""),
                     node.get("Name", "").split(".")[0]}
            return bool(names & set(self.cfg["allowed_tailscale_nodes"]))
        except Exception:
            return False


def serve_on(ctx: AgentContext, host: str, port: int) -> ThreadingHTTPServer:
    handler = type("BoundHandler", (Handler,), {"ctx": ctx})
    srv = ThreadingHTTPServer((host, port), handler)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, name=f"http-{host}", daemon=True).start()
    log.info("listening on %s:%s", host, port)
    return srv


def run_agent() -> None:
    cfg = load_config()
    ctx = AgentContext(cfg)
    stop = threading.Event()
    port = cfg["listen_port"]
    if cfg["bind_loopback"]:
        serve_on(ctx, "127.0.0.1", port)
    front = None
    if cfg.get("front_port"):
        from search_front import start_front      # search UI front door (wake on demand + who's asking)
        try:
            front = start_front(ctx, cfg["front_port"], cfg["orchestrator_url"], cfg["tailscale_path"], cfg)
        except OSError as e:
            log.warning("cannot start front door on %s: %s", cfg["front_port"], e)
    threading.Thread(target=ctx.vm.idle_loop, args=(stop,), daemon=True).start()
    if cfg.get("lmstudio_logs_off", True):
        from lmstudio_logs import LmLogGuard
        ctx.lmlogs = LmLogGuard()
        threading.Thread(target=ctx.lmlogs.loop, args=(stop,), name="lm-logs", daemon=True).start()
    if cfg.get("dns_port"):
        try:
            import dns_cache
            host, _, sport = cfg.get("vpn_socks", "127.0.0.1:38521").rpartition(":")
            ctx.dns = dns_cache.Resolver(APP_DIR / "dns", APP_DIR / "dns" / "settings.json", vm=ctx.vm,
                                         socks=(host, int(sport)), vpn_resolver=cfg.get("dns_vpn_resolver", "10.2.0.1"))
            ctx.vm.vpn_dns_last_used = lambda: ctx.dns.last_ok.get("vpn", 0) if ctx.dns.vpn_on else 0
            threading.Thread(target=ctx.dns.upkeep, args=(stop,), name="dns-upkeep", daemon=True).start()
        except Exception as e:
            log.warning("tailnet DNS cache disabled: %s", e)
            ctx.dns = None

    ts_server: ThreadingHTTPServer | None = None
    front_ip_server: ThreadingHTTPServer | None = None
    dns_servers: list = []
    ts_ip: str | None = None
    try:
        while True:
            # Tailscale may come up after us, or its IP may change: (re)bind as needed.
            if cfg["bind_tailscale"]:
                ip = ctx.tailscale_ip()
                if ip and ip != ts_ip:
                    if ts_server:
                        ts_server.shutdown()
                    try:
                        ts_server, ts_ip = serve_on(ctx, ip, port), ip
                    except OSError as e:
                        log.warning("cannot bind %s:%s (%s)", ip, port, e)
                    if front is not None and cfg.get("front_ip_port"):
                        from search_front import start_front_direct
                        if front_ip_server:
                            front_ip_server.shutdown()
                            front_ip_server = None
                        try:
                            front_ip_server = start_front_direct(front, ip, cfg["front_ip_port"])
                        except OSError as e:
                            log.warning("cannot bind front door on %s:%s (%s)", ip, cfg["front_ip_port"], e)
                    if ctx.dns is not None:
                        import dns_cache
                        for srv in dns_servers:
                            srv.shutdown()
                            srv.server_close()
                        try:
                            dns_servers = dns_cache.serve(ctx.dns, ip, cfg["dns_port"])
                        except OSError as e:
                            dns_servers = []
                            log.warning("cannot bind DNS on %s:%s (%s)", ip, cfg["dns_port"], e)
            time.sleep(30)
    except KeyboardInterrupt:
        stop.set()


# --------------------------------------------------------------------------- CLI

def setup_logging(verbose: bool) -> None:
    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    handlers: list[logging.Handler] = [
        logging.handlers.RotatingFileHandler(LOG_PATH, maxBytes=1_000_000, backupCount=3, encoding="utf-8")]
    if sys.stderr and not sys.executable.lower().endswith("pythonw.exe"):
        handlers.append(logging.StreamHandler())
    logging.basicConfig(level=logging.DEBUG if verbose else logging.INFO, handlers=handlers,
                        format="%(asctime)s %(levelname)s %(message)s")


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = p.add_subparsers(dest="cmd")
    sub.add_parser("run", help="run the agent (default)")
    a = sub.add_parser("add-device", help="issue a key for a new client device")
    a.add_argument("name")
    a.add_argument("--scope", action="append", choices=SCOPES,
                   help="what the key may do (repeatable; default: search)")
    a.add_argument("--host", help="tailnet hostname/IP to embed in the pairing payload (for phones)")
    a.add_argument("--qr", action="store_true", help="also print the pairing payload as a terminal QR code "
                   "(needs: pip install qrcode)")
    r = sub.add_parser("revoke-device", help="disable a device key")
    r.add_argument("name")
    sub.add_parser("list-devices")
    p.add_argument("-v", "--verbose", action="store_true")
    args = p.parse_args(argv)
    load_config()  # writes defaults to agent.json on first use

    if args.cmd == "add-device":
        devices = load_devices()
        if args.name in devices and devices[args.name].get("enabled", True):
            print(f"device {args.name!r} already exists; revoke it first", file=sys.stderr)
            return 1
        key = base64.urlsafe_b64encode(secrets.token_bytes(32)).decode().rstrip("=")
        scopes = sorted(set(args.scope or ["search"]))
        devices[args.name] = {"key": key, "enabled": True, "created": int(time.time()), "scopes": scopes}
        save_devices(devices)
        payload = {"device": args.name, "key": key, "port": load_config()["listen_port"], "scopes": scopes}
        if args.host:
            payload["host"] = args.host
        print(json.dumps(payload))
        if args.qr:
            try:
                import qrcode
            except ImportError:
                print("(pip install qrcode for a QR code; or paste the JSON above into the app)", file=sys.stderr)
            else:
                q = qrcode.QRCode(border=2)
                q.add_data("sharxearch-pair:" + json.dumps(payload, separators=(",", ":")))
                q.print_ascii(invert=True)
        return 0
    if args.cmd == "revoke-device":
        devices = load_devices()
        if args.name not in devices:
            print("no such device", file=sys.stderr)
            return 1
        devices[args.name]["enabled"] = False
        save_devices(devices)
        return 0
    if args.cmd == "list-devices":
        for name, d in load_devices().items():
            print(f"{name}\t{'enabled' if d.get('enabled', True) else 'revoked'}\t{','.join(device_scopes(d))}")
        return 0

    setup_logging(args.verbose)
    run_agent()
    return 0


if __name__ == "__main__":
    sys.exit(main())
