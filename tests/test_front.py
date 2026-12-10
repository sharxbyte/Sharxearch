"""The front door: file search, the optimizer page, who may reach what, and the AI model choice. No VM, no Tailscale."""
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import _common as T


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Upstream(BaseHTTPRequestHandler):
    """Stands in for the search server and for LM Studio."""

    def do_GET(self):
        if self.path == "/v1/models":
            body = {"data": [{"id": "text-embedding-x"}, {"id": "some-chat-model"}]}
        else:
            body = {"role": self.headers.get("X-Sharxearch-Role"), "user": self.headers.get("X-Sharxearch-User")}
        data = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *a):
        pass


def get(url, headers=None, data=None):
    req = urllib.request.Request(url, headers=headers or {}, data=data)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


if __name__ == "__main__":
    import file_index as ix
    import search_front
    import wake_agent

    roots = T.test_roots(1)
    sample = os.path.join(roots[0], "sample")
    os.makedirs(sample)
    for n in ("garden budget.txt", "other.txt"):
        with open(os.path.join(sample, n), "w") as f:
            f.write("budget forecast for the greenhouse project\n" * 20)
    ix.ensure_dir()
    ix.CONF_PATH.write_text(json.dumps({"roots": [sample], "exclude": []}), encoding="utf-8")
    subprocess.run([sys.executable, ix.__file__, "scan"], capture_output=True, env=os.environ, timeout=300)

    up = ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
    threading.Thread(target=up.serve_forever, daemon=True).start()
    up_url = f"http://127.0.0.1:{up.server_address[1]}"
    cfg = dict(wake_agent.DEFAULT_CONFIG, optimizer_port=free_port(), lms_url=up_url, orchestrator_url=up_url,
               tailscale_path="no-such-tailscale.exe")
    ctx = wake_agent.AgentContext(cfg)
    ctx.vm.backend_healthy = lambda: True
    port = free_port()
    srv = search_front.start_front(ctx, port, up_url, cfg["tailscale_path"], cfg)
    base, opt = f"http://127.0.0.1:{port}", f"http://127.0.0.1:{cfg['optimizer_port']}"
    try:
        hits = json.loads(get(base + "/pc/search?q=greenhouse")[1])["results"]
        T.check("file search finds files by their text", len(hits) == 2)
        T.check("a file in the index can be downloaded", b"greenhouse" in get(f"{base}/pc/file?id={hits[0]['id']}")[1])
        T.check("this PC is the owner", json.loads(get(base + "/api/me")[1])["role"] == "owner")
        spoof = json.loads(get(base + "/api/me", {"X-Sharxearch-Role": "owner", "X-Forwarded-For": "100.101.102.103"})[1])
        T.check("a device that can't be identified is a guest, whatever it claims", spoof["role"] == "guest")
        T.check("guests can't see My PC", get(base + "/pc/status", {"X-Forwarded-For": "100.101.102.103"})[0] == 404)
        T.check("internal pages aren't served", get(base + "/internal/idle")[0] == 404)

        code, page = get(opt + "/")
        T.check("optimizer page opens", code == 200 and b"File Optimizer" in page)
        drives = json.loads(get(opt + "/opt/drives")[1])
        T.check("optimizer lists drives", bool(drives["drives"]))
        T.check("nothing personal is protected by default", not [p for p in drives["protected"] if "game" in p.lower()])
        T.check("optimizer refuses other Host names", get(opt + "/opt/settings", {"Host": "evil.example"})[0] == 403)
        T.check("optimizer refuses cross-site requests",
                get(opt + "/opt/settings", {"Origin": "https://evil.example"}, b"{}")[0] == 403)
        # installed in a folder of its own, the agent uses that folder without being told
        home = os.path.join(T.HOME, "elsewhere")
        os.makedirs(os.path.join(home, "agent"))
        shutil.copy(wake_agent.__file__, os.path.join(home, "agent"))
        with open(os.path.join(home, "agent.json"), "w") as f:
            f.write("{}")
        env = {k: v for k, v in os.environ.items() if k != "SHARXEARCH_HOME"}
        out = subprocess.run([sys.executable, "-c", "import wake_agent as w, os; print(w.APP_DIR); print(os.environ['SHARXEARCH_HOME'])"],
                             cwd=os.path.join(home, "agent"), env=env, capture_output=True, text=True).stdout.split("\n")
        T.check("the agent finds its own app folder", all(os.path.samefile(p, home) for p in out[:2] if p) and len(out) == 3)
        pc = srv.RequestHandlerClass.pc
        T.check("without a configured model, the first chat model is used", pc.model == "some-chat-model")
    finally:
        T.cleanup(roots)
    T.finish()
