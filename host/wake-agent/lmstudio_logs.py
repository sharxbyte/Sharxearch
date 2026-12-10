"""Keep LM Studio from keeping a record of what Sharxearch asks it.

LM Studio's local server writes requests (prompts, so search words) to ~/.lmstudio/server-logs. It has
switches for this in .internal/http-server-config.json; this module keeps them off:
    fileLoggingMode "off", logSensitiveData false, verbose false, logIncomingTokens false
and shreds any server log file that appears anyway (overwritten with zeros, then truncated and
deleted): at start, after every search the front door passes through, and once a minute.

On an SSD, overwriting doesn't guarantee the old blocks are physically erased (the drive remaps
writes); with logging off nothing new is written in the first place.
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from pathlib import Path

log = logging.getLogger("sharxearch-agent.lmlogs")

QUIET = {"fileLoggingMode": "off", "logSensitiveData": False, "verbose": False, "logIncomingTokens": False}


class LmLogGuard:
    def __init__(self, home: Path | None = None):
        self.home = home or Path.home() / ".lmstudio"
        self.config = self.home / ".internal" / "http-server-config.json"
        self.logs = self.home / "server-logs"
        self._timer_lock = threading.Lock()
        self._pending = False

    # -- the off switch
    def enforce(self) -> bool:
        """Turn LM Studio's server logging off in its config. True if the file had to be changed."""
        try:
            cfg = json.loads(self.config.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return False
        if all(cfg.get(k) == v for k, v in QUIET.items()):
            return False
        cfg.update(QUIET)
        tmp = self.config.with_suffix(".sharxearch.tmp")
        tmp.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
        os.replace(tmp, self.config)
        log.info("LM Studio server logging switched off")
        return True

    # -- shredding
    @staticmethod
    def shred(path: Path) -> None:
        try:
            size = path.stat().st_size
            if size:
                with open(path, "r+b", buffering=0) as f:
                    zeros = b"\0" * 65536
                    left = size
                    while left > 0:
                        n = min(left, len(zeros))
                        f.write(zeros[:n])
                        left -= n
                    os.fsync(f.fileno())
                    f.truncate(0)
            path.unlink()
        except PermissionError:
            pass                       # held open without delete sharing: zeroed/truncated, gone next sweep
        except FileNotFoundError:
            pass
        except OSError as e:
            log.debug("shred failed: %s", type(e).__name__)

    def sweep(self) -> int:
        self.enforce()
        n = 0
        if self.logs.is_dir():
            for p in sorted(self.logs.rglob("*"), reverse=True):
                if p.is_file():
                    self.shred(p)
                    n += 1
                elif p.is_dir():
                    try:
                        p.rmdir()
                    except OSError:
                        pass
        state = self.home / ".internal" / "server-logs-state.json"
        if state.exists():
            self.shred(state)
        return n

    def after_request(self) -> None:
        """Called by the front door after a search or chat: sweep shortly after (LM Studio writes its
        log line when the response finishes). Several requests in a row share one sweep."""
        with self._timer_lock:
            if self._pending:
                return
            self._pending = True

        def run():
            time.sleep(5)
            with self._timer_lock:
                self._pending = False
            self.sweep()

        threading.Thread(target=run, daemon=True).start()

    def loop(self, stop: threading.Event) -> None:
        self.sweep()
        while not stop.wait(60):
            self.sweep()
