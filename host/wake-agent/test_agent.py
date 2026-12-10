"""Auth/protocol tests for the wake agent. Run: python -m unittest test_agent (from this folder)."""
import os
import secrets
import tempfile
import time
import unittest
import urllib.error
import urllib.request

os.environ["SHARXEARCH_HOME"] = tempfile.mkdtemp(prefix="sharxearch-test-")

import wake_agent as agent  # noqa: E402
from wake_client import call  # noqa: E402


class FakeVM:
    def __init__(self):
        self.wakes = 0

    def wake(self):
        self.wakes += 1
        return {"vm": "running", "search": "starting"}

    def status(self):
        return {"vm": "running", "search": "ready"}


class FakeRemote:
    def __init__(self):
        self.wakes = 0
        self.closes = 0

    def wake(self):
        self.wakes += 1
        return {"host": "online", "internet": True, "teamviewer": {"service": "running", "app": True}}

    def close(self):
        self.closes += 1
        return {"host": "online", "internet": True, "teamviewer": {"service": "running", "app": False}}

    def status(self):
        return {"host": "online", "internet": True, "teamviewer": {"service": "running", "app": False}}


class AgentTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        agent.main(["add-device", "test-dev"])
        cls.key = agent.load_devices()["test-dev"]["key"]
        cfg = dict(agent.DEFAULT_CONFIG, ban_after_failures=5, rate_limit_per_minute=1000)
        cls.ctx = agent.AgentContext(cfg)
        cls.ctx.vm = FakeVM()
        cls.ctx.remote = FakeRemote()
        agent.main(["add-device", "phone", "--scope", "remote"])
        cls.phone_key = agent.load_devices()["phone"]["key"]
        agent.main(["add-device", "both", "--scope", "remote", "--scope", "search"])
        cls.both_key = agent.load_devices()["both"]["key"]
        cls.srv = agent.serve_on(cls.ctx, "127.0.0.1", 0)
        cls.url = f"http://127.0.0.1:{cls.srv.server_address[1]}"

    def setUp(self):
        self.ctx.guard.banned_until.clear()
        self.ctx.guard.failures.clear()

    def raw(self, method, path, headers=None, data=None):
        req = urllib.request.Request(self.url + path, method=method, data=data, headers=headers or {})
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status
        except urllib.error.HTTPError as e:
            return e.code

    def signed_headers(self, method, path, key=None, ts=None, nonce=None, device="test-dev"):
        ts = ts or str(int(time.time()))
        nonce = nonce or secrets.token_hex(16)
        return {"X-Sharxearch-Device": device, "X-Sharxearch-Ts": ts, "X-Sharxearch-Nonce": nonce,
                "X-Sharxearch-Sig": agent.sign(key or self.key, method, path, ts, nonce, device)}

    def test_valid_wake_and_status(self):
        before = self.ctx.vm.wakes
        self.assertEqual(call(self.url, "test-dev", self.key, "POST", "/v1/wake")["vm"], "running")
        self.assertEqual(self.ctx.vm.wakes, before + 1)
        self.assertEqual(call(self.url, "test-dev", self.key, "GET", "/v1/status")["search"], "ready")

    def test_unsigned_rejected(self):
        self.assertEqual(self.raw("POST", "/v1/wake", data=b""), 401)

    def test_wrong_key_rejected(self):
        bad = agent.base64.urlsafe_b64encode(secrets.token_bytes(32)).decode()
        self.assertEqual(self.raw("POST", "/v1/wake", self.signed_headers("POST", "/v1/wake", key=bad), b""), 401)

    def test_replay_rejected(self):
        h = self.signed_headers("POST", "/v1/wake")
        self.assertEqual(self.raw("POST", "/v1/wake", h, b""), 200)
        self.assertEqual(self.raw("POST", "/v1/wake", h, b""), 401)

    def test_stale_timestamp_rejected(self):
        h = self.signed_headers("POST", "/v1/wake", ts=str(int(time.time()) - 600))
        self.assertEqual(self.raw("POST", "/v1/wake", h, b""), 401)

    def test_signature_bound_to_path(self):
        h = self.signed_headers("GET", "/v1/status")
        self.assertEqual(self.raw("POST", "/v1/wake", h, b""), 401)

    def test_only_two_endpoints(self):
        self.assertEqual(self.raw("GET", "/"), 404)
        self.assertEqual(self.raw("POST", "/v1/shutdown", self.signed_headers("POST", "/v1/shutdown"), b""), 404)
        self.assertEqual(self.raw("PUT", "/v1/wake", data=b"x"), 405)

    def test_body_rejected(self):
        self.assertEqual(self.raw("POST", "/v1/wake", self.signed_headers("POST", "/v1/wake"), b"payload"), 400)

    def test_revoked_device_rejected(self):
        agent.main(["add-device", "temp-dev"])
        k = agent.load_devices()["temp-dev"]["key"]
        agent.main(["revoke-device", "temp-dev"])
        h = self.signed_headers("POST", "/v1/wake", key=k, device="temp-dev")
        self.assertEqual(self.raw("POST", "/v1/wake", h, b""), 401)

    def test_ban_after_failures(self):
        for _ in range(5):
            self.raw("POST", "/v1/wake", data=b"")
        # even a valid request is now refused for this IP
        self.assertEqual(self.raw("POST", "/v1/wake", self.signed_headers("POST", "/v1/wake"), b""), 429)


    # ---- scopes / WakeRemote
    def test_legacy_key_is_search_only(self):
        devices = agent.load_devices()
        devices["legacy"] = {"key": self.key, "enabled": True}          # no "scopes" field
        agent.save_devices(devices)
        self.assertEqual(call(self.url, "legacy", self.key, "GET", "/v1/status")["search"], "ready")
        self.assertEqual(self.raw("GET", "/v1/remote/status",
                                  self.signed_headers("GET", "/v1/remote/status", device="legacy")), 401)

    def test_search_key_cannot_use_remote(self):
        before = self.ctx.remote.wakes
        h = self.signed_headers("POST", "/v1/remote/wake")
        self.assertEqual(self.raw("POST", "/v1/remote/wake", h, b""), 401)
        self.assertEqual(self.ctx.remote.wakes, before)                  # refused before doing any work

    def test_remote_key_cannot_wake_vm(self):
        before = self.ctx.vm.wakes
        h = self.signed_headers("POST", "/v1/wake", key=self.phone_key, device="phone")
        self.assertEqual(self.raw("POST", "/v1/wake", h, b""), 401)
        self.assertEqual(self.ctx.vm.wakes, before)

    def test_remote_key_wake_and_status(self):
        before = self.ctx.remote.wakes
        self.assertTrue(call(self.url, "phone", self.phone_key, "POST", "/v1/remote/wake")["teamviewer"]["app"])
        self.assertEqual(self.ctx.remote.wakes, before + 1)
        self.assertEqual(call(self.url, "phone", self.phone_key, "GET", "/v1/remote/status")["host"], "online")

    def test_multi_scope_key(self):
        call(self.url, "both", self.both_key, "GET", "/v1/status")
        call(self.url, "both", self.both_key, "GET", "/v1/remote/status")

    def test_remote_close(self):
        before = self.ctx.remote.closes
        self.assertFalse(call(self.url, "phone", self.phone_key, "POST", "/v1/remote/close")["teamviewer"]["app"])
        self.assertEqual(self.ctx.remote.closes, before + 1)
        h = self.signed_headers("POST", "/v1/remote/close")          # search-only key
        self.assertEqual(self.raw("POST", "/v1/remote/close", h, b""), 401)
        self.assertEqual(self.ctx.remote.closes, before + 1)

    def test_remote_wrong_method(self):
        h = self.signed_headers("GET", "/v1/remote/wake", key=self.phone_key, device="phone")
        self.assertEqual(self.raw("GET", "/v1/remote/wake", h), 404)


if __name__ == "__main__":
    unittest.main()
