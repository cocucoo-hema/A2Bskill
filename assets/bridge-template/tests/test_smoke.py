"""Smoke tests: fake A-end + real gateway server — no external network, stdlib only.

Run with:  python3 -m unittest discover -s tests -t .
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from mb import console as console_mod                      # noqa: E402
from mb import loomy as loomy_mod                           # noqa: E402
from mb.agents import DshWriter, AgentError                 # noqa: E402
from mb.checkin import run_checkin                          # noqa: E402
from mb.config import DEFAULTS, _merge                      # noqa: E402
from mb.gateway import make_server                          # noqa: E402
from mb.guard import RateGuard                              # noqa: E402
from mb.providers import Provider, make_provider            # noqa: E402
from mb.store import Account, Store                             # noqa: E402


class FakeUpstream:
    """Minimal OpenAI-ish A-end with per-token failure modes."""

    def __init__(self) -> None:
        self.calls = []
        self.mode = "ok"            # ok | quota | rate | fallback
        self.tokens = {"tok-123"}
        self.token_modes = {}       # token -> mode override
        self._server = None

    def start(self) -> str:
        upstream = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):                   # noqa: D401
                return

            def _send(self, status, obj, headers=None):
                raw = json.dumps(obj).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                for key, value in (headers or {}).items():
                    self.send_header(key, value)
                self.end_headers()
                self.wfile.write(raw)

            def _token(self):
                auth = self.headers.get("Authorization") or ""
                return auth[7:] if auth.startswith("Bearer ") else ""

            def do_GET(self):                           # noqa: N802
                token = self._token()
                upstream.calls.append(("GET", self.path, None, token))
                if token not in upstream.tokens:
                    return self._send(401, {"error": {"message": "bad token"}})
                if self.path.endswith("/models"):
                    return self._send(200, {"object": "list",
                                            "data": [{"id": "fake-a"}, {"id": "fake-b"}]})
                return self._send(404, {})

            def do_POST(self):                          # noqa: N802
                raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                body = json.loads(raw or b"{}")
                token = self._token()
                upstream.calls.append(("POST", self.path, body, token))
                if token not in upstream.tokens:
                    return self._send(401, {"error": {"message": "bad token"}})
                mode = upstream.token_modes.get(token, upstream.mode)
                if mode == "quota":
                    return self._send(402, {"error": {"message": "insufficient points"}})
                if mode == "rate":
                    return self._send(429, {"error": {"message": "too many"}}, {"Retry-After": "1"})
                model = body.get("model", "fake-a")
                returned = "silent-other-model" if mode == "fallback" else model
                if body.get("stream"):
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    chunks = [
                        {"choices": [{"delta": {"content": "hi"}}]},
                        {"choices": [], "usage": {"prompt_tokens": 2, "completion_tokens": 1}},
                    ]
                    for chunk in chunks:
                        self.wfile.write(("data: " + json.dumps({**chunk, "model": returned}) + "\n\n").encode())
                    self.wfile.write(b"data: [DONE]\n\n")
                    self.wfile.flush()
                    return
                return self._send(200, {
                    "id": "x", "object": "chat.completion", "model": returned,
                    "choices": [{"index": 0, "message": {"role": "assistant", "content": "hello"},
                                 "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 3, "completion_tokens": 2},
                })

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        threading.Thread(target=self._server.serve_forever, daemon=True).start()
        return f"http://127.0.0.1:{self._server.server_address[1]}/v1"

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()


def make_cfg(base: str, log_dir: Path, **extra) -> dict:
    cfg = _merge(DEFAULTS, {
        "platform": "fake", "platform_label": "Fake",
        "gateway_api_key": "gw-key",
        "upstream": {"base_url": base, "auth": "bearer",
                     "models_path": "/models", "chat_path": "/chat/completions"},
        "guard": {"max_concurrent": 2, "min_interval_seconds": 0,
                  "max_requests_per_minute": 0, "max_queue_wait_seconds": 0.2,
                  "rate_limit_cooldown_seconds": 0.8},
        "log_dir": str(log_dir),
        "timeout": 5,
        "quota_cooldown_seconds": 60,
    })
    return _merge(cfg, extra)


class TestGateway(unittest.TestCase):
    API_KEY = "gw-key"

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.upstream = FakeUpstream()
        base = self.upstream.start()
        self.cfg = make_cfg(base, self.dir / "logs")
        self.store = Store(self.dir / "accounts.json", self.cfg)
        self.store.set_token("tok-123", "tester")
        self.guard = RateGuard(self.cfg)
        self.server = make_server(self.cfg, self.store, make_provider(self.cfg),
                                  self.guard, port=0)
        self.port = self.server.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.upstream.stop()
        self.tmp.cleanup()

    # -- helpers --------------------------------------------------------
    def _get(self, path, key=None):
        headers = {"Authorization": "Bearer " + key} if key else {}
        req = urllib.request.Request(self.base + path, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, dict(resp.headers), resp.read()
        except urllib.error.HTTPError as exc:
            return exc.code, dict(exc.headers), exc.read()

    def _post(self, path, payload, key=None):
        headers = {"Content-Type": "application/json"}
        if key:
            headers["Authorization"] = "Bearer " + key
        req = urllib.request.Request(self.base + path, data=json.dumps(payload).encode(),
                                     method="POST", headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, dict(resp.headers), resp.read()
        except urllib.error.HTTPError as exc:
            return exc.code, dict(exc.headers), exc.read()

    # -- tests ----------------------------------------------------------
    def test_health_and_models_auth(self):
        status, _h, raw = self._get("/health")
        self.assertEqual(status, 200)
        health = json.loads(raw)
        self.assertTrue(health["ok"])
        self.assertEqual(health["accounts_total"], 1)
        self.assertEqual(health["accounts_usable"], 1)

        status, _h, _raw = self._get("/v1/models")            # no key → 401
        self.assertEqual(status, 401)
        status, _h, raw = self._get("/v1/models", self.API_KEY)
        self.assertEqual(status, 200)
        ids = [m["id"] for m in json.loads(raw)["data"]]
        self.assertEqual(ids, ["fake-a", "fake-b"])

    def test_chat_passthrough_and_log(self):
        status, _h, raw = self._post("/v1/chat/completions",
                                     {"model": "fake-a", "messages": [{"role": "user", "content": "hi"}]},
                                     self.API_KEY)
        self.assertEqual(status, 200)
        body = json.loads(raw)
        self.assertEqual(body["model"], "fake-a")
        self.assertEqual(body["choices"][0]["message"]["content"], "hello")
        log = (self.dir / "logs" / "gateway.log").read_text(encoding="utf-8")
        self.assertIn("model=fake-a", log)
        self.assertIn("in=3", log)

    def test_upstream_401_marks_login_lost(self):
        self.upstream.tokens = {"rotated"}                    # stored token now invalid
        status, _h, raw = self._post("/v1/chat/completions",
                                     {"model": "fake-a", "messages": []}, self.API_KEY)
        self.assertEqual(status, 401)
        self.assertIn("控制台", json.loads(raw)["error"]["message"])
        self.assertTrue(self.store.account.last_error)
        self.assertTrue(self.store.account.auth_failed)

    def test_upstream_402_is_quota_error(self):
        self.upstream.mode = "quota"
        status, _h, raw = self._post("/v1/chat/completions",
                                     {"model": "fake-a", "messages": []}, self.API_KEY)
        self.assertEqual(status, 402)
        self.assertIn("额度不足", json.loads(raw)["error"]["message"])

    def test_upstream_429_backs_off_without_hammering(self):
        self.upstream.mode = "rate"
        status, headers, _raw = self._post("/v1/chat/completions",
                                           {"model": "fake-a", "messages": []}, self.API_KEY)
        self.assertEqual(status, 429)
        self.assertTrue(headers.get("Retry-After"))
        calls_after_first = len(self.upstream.calls)
        # immediate retry inside the backoff window must be answered locally
        status2, _h2, _raw2 = self._post("/v1/chat/completions",
                                         {"model": "fake-a", "messages": []}, self.API_KEY)
        self.assertEqual(status2, 429)
        self.assertEqual(len(self.upstream.calls), calls_after_first)

    def test_stream_passthrough(self):
        status, headers, raw = self._post("/v1/chat/completions",
                                          {"model": "fake-a", "stream": True,
                                           "messages": [{"role": "user", "content": "hi"}]},
                                          self.API_KEY)
        self.assertEqual(status, 200)
        self.assertIn("text/event-stream", headers.get("Content-Type", ""))
        self.assertIn(b"data: [DONE]", raw)
        log = (self.dir / "logs" / "gateway.log").read_text(encoding="utf-8")
        self.assertIn("note=stream", log)

    def test_model_field_is_not_rewritten(self):
        # Upstream silently answers with another model: the gateway must pass
        # that through unchanged so verification can catch it.
        self.upstream.mode = "fallback"
        status, _h, raw = self._post("/v1/chat/completions",
                                     {"model": "fake-a", "messages": []}, self.API_KEY)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(raw)["model"], "silent-other-model")


class TestMultiAccountGateway(unittest.TestCase):
    API_KEY = "gw-key"

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.upstream = FakeUpstream()
        self.upstream.tokens = {"tok-a", "tok-b"}
        base = self.upstream.start()
        self.cfg = make_cfg(base, self.dir / "logs", strategy="round_robin")
        self.store = Store(self.dir / "accounts.json", self.cfg)
        self.store.set_token("tok-a", "a", "acc-a")
        self.store.set_token("tok-b", "b", "acc-b")
        self.server = make_server(self.cfg, self.store, make_provider(self.cfg), None, port=0)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.upstream.stop()
        self.tmp.cleanup()

    def _post(self, payload):
        req = urllib.request.Request(
            self.base + "/v1/chat/completions", data=json.dumps(payload).encode(),
            method="POST", headers={"Content-Type": "application/json",
                                    "Authorization": "Bearer " + self.API_KEY})
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, dict(resp.headers), resp.read()
        except urllib.error.HTTPError as exc:
            return exc.code, dict(exc.headers), exc.read()

    def _tokens_used(self):
        return [c[3] for c in self.upstream.calls if c[0] == "POST"]

    def test_round_robin_rotates_accounts(self):
        for _ in range(4):
            status, _h, _raw = self._post({"model": "fake-a", "messages": []})
            self.assertEqual(status, 200)
        self.assertEqual(self._tokens_used(), ["tok-a", "tok-b", "tok-a", "tok-b"])

    def test_401_fails_over_to_next_account(self):
        self.upstream.tokens = {"tok-b"}                      # tok-a is dead
        self.store.set_strategy("balance")                    # acc-a first (equal quota)
        status, _h, raw = self._post({"model": "fake-a", "messages": []})
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(raw)["model"], "fake-a")
        self.assertEqual(self._tokens_used(), ["tok-a", "tok-b"])
        self.assertTrue(self.store.find("acc-a").auth_failed)
        self.assertFalse(self.store.find("acc-b").auth_failed)

    def test_402_cools_account_and_fails_over(self):
        self.store.set_strategy("balance")
        self.upstream.token_modes = {"tok-a": "quota"}
        status, _h, raw = self._post({"model": "fake-a", "messages": []})
        self.assertEqual(status, 200)
        self.assertEqual(self._tokens_used(), ["tok-a", "tok-b"])
        self.assertGreater(self.store.find("acc-a").cooldown_until, 0)
        # next request skips the cooling account entirely
        self.upstream.calls.clear()
        status2, _h2, _raw2 = self._post({"model": "fake-a", "messages": []})
        self.assertEqual(status2, 200)
        self.assertEqual(self._tokens_used(), ["tok-b"])

    def test_all_accounts_quota_returns_402(self):
        self.upstream.token_modes = {"tok-a": "quota", "tok-b": "quota"}
        self.store.set_strategy("balance")
        status, _h, raw = self._post({"model": "fake-a", "messages": []})
        self.assertEqual(status, 402)
        self.assertIn("额度不足", json.loads(raw)["error"]["message"])

    def test_all_accounts_rate_limited_returns_429(self):
        self.upstream.mode = "rate"
        self.store.set_strategy("balance")
        status, headers, _raw = self._post({"model": "fake-a", "messages": []})
        self.assertEqual(status, 429)
        self.assertTrue(headers.get("Retry-After"))
        calls = len(self.upstream.calls)
        status2, headers2, _raw2 = self._post({"model": "fake-a", "messages": []})
        self.assertEqual(status2, 429)
        self.assertTrue(headers2.get("Retry-After"))
        self.assertEqual(len(self.upstream.calls), calls)


class TestStoreRouting(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.cfg = _merge(DEFAULTS, {"strategy": "balance"})
        self.store = Store(self.dir / "accounts.json", self.cfg)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_strategies(self):
        a = self.store.set_token("t-a", "a", "a")
        b = self.store.set_token("t-b", "b", "b")
        a.quota = {"available": 100}
        b.quota = {"available": 500}
        self.assertEqual(self.store.pick().name, "b")          # balance
        self.store.set_strategy("round_robin")
        self.assertEqual([self.store.pick().name for _ in range(4)], ["a", "b", "a", "b"])
        self.store.set_strategy("lru")
        a.last_used, b.last_used = 20.0, 10.0
        self.assertEqual(self.store.pick().name, "b")          # least recently used
        self.store.set_active("a")
        self.assertEqual(self.store.pick().name, "a")          # manual pin wins

    def test_pick_skips_unusable_accounts(self):
        a = self.store.set_token("t-a", "a", "a")
        b = self.store.set_token("t-b", "b", "b")
        a.auth_failed = True
        self.assertEqual(self.store.pick().name, "b")
        b.cooldown_until = 9e12
        self.assertIsNone(self.store.pick())
        self.assertGreater(self.store.wait_seconds(), 0)
        b.cooldown_until = 0
        b.rate_limit_until = 9e12
        self.assertIsNone(self.store.pick())
        self.assertEqual(self.store.pick(exclude={"b"}), None)

    def test_accounts_persist_roundtrip(self):
        self.store.set_token("t-a", "a", "a", identity={"devid": "web-x"})
        self.store.set_strategy("lru")
        again = Store(self.dir / "accounts.json", self.cfg)
        self.assertEqual([a.name for a in again.accounts], ["a"])
        self.assertEqual(again.accounts[0].identity.get("devid"), "web-x")
        self.assertEqual(again.strategy, "lru")


class FakeCheckinProvider(Provider):
    name = "fake-checkin"

    def __init__(self, cfg, results):
        super().__init__(cfg)
        self.results = list(results)
        self.calls = 0

    def capabilities(self):
        caps = super().capabilities()
        caps["checkin"] = True
        return caps

    def checkin(self, account):
        self.calls += 1
        return self.results.pop(0) if self.results else {"ok": False, "error": "no more"}


class TestCheckin(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.cfg = _merge(DEFAULTS, {"checkin_retry_seconds": 1800})
        self.store = Store(self.dir / "accounts.json", self.cfg)
        self.account = self.store.set_token("tok", "a", "a")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_rejected_claim_is_remembered_and_throttled(self):
        provider = FakeCheckinProvider(self.cfg, [
            {"ok": False, "claimed": False, "status": "available", "amount": 100,
             "error": "当前账号暂不满足领取条件"},
            {"ok": True, "claimed": True, "status": "claimed", "amount": 100,
             "business_date": "2099-01-01"},
        ])
        first = run_checkin(provider, self.account, self.cfg)
        self.assertFalse(first["claimed"])
        self.assertEqual(first["error"], "当前账号暂不满足领取条件")
        self.assertEqual(provider.calls, 1)
        # automatic retry inside the throttle window does not hit the upstream
        second = run_checkin(provider, self.account, self.cfg)
        self.assertTrue(second.get("throttled"))
        self.assertEqual(provider.calls, 1)
        # a manual click (force) retries once and clears the error on success
        third = run_checkin(provider, self.account, self.cfg, force=True)
        self.assertTrue(third["claimed"])
        self.assertEqual(provider.calls, 2)
        self.assertEqual(self.account.daily_checkin_error, "")
        # persisted across restarts (gateway/console save the store after a pass)
        self.store.save()
        again = Store(self.dir / "accounts.json", self.cfg).find("a")
        self.assertEqual(again.daily_checkin_amount, 100)
        self.assertEqual(again.daily_checkin_status, "claimed")


class TestDshWriter(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.env = mock.patch.dict(os.environ, {"HOME": str(self.home)})
        self.env.start()
        self.patch_file = self.home / ".dsh" / "profiles" / "desktop" / "cordis.patch.yml"
        self.patch_file.parent.mkdir(parents=True)
        self.original = "- insert:\n    - id: llm-pi-ai-existing\n      name: '@deepseek-ai/dsh-llm-pi-ai/provider'\n"
        self.patch_file.write_text(self.original, encoding="utf-8")
        self.writer = DshWriter()

    def tearDown(self) -> None:
        self.env.stop()
        self.tmp.cleanup()

    def test_apply_is_idempotent_and_preserves_other_entries(self):
        result = self.writer.apply(models=["m1", "m2"], base_url="http://127.0.0.1:17890",
                                   api_key="local", platform_label="Loomy")
        self.assertFalse(result["manual"])
        self.assertTrue(result["backup"])
        text = self.patch_file.read_text(encoding="utf-8")
        self.assertIn("llm-pi-ai-existing", text)
        self.assertIn("llm-pi-ai-model-bridge", text)
        self.assertIn('baseURL: "http://127.0.0.1:17890/v1"', text)
        self.assertEqual(text.count(self.writer.START), 1)
        self.assertEqual(self.writer.installed("http://127.0.0.1:17890"), ["m1", "m2"])

        self.writer.apply(models=["m3"], base_url="http://127.0.0.1:17890",
                          api_key="local", platform_label="Loomy")
        text2 = self.patch_file.read_text(encoding="utf-8")
        self.assertEqual(text2.count(self.writer.START), 1)
        self.assertEqual(self.writer.installed("http://127.0.0.1:17890"), ["m3"])
        self.assertNotIn('"m1"', text2)

        self.writer.remove(base_url="http://127.0.0.1:17890")
        text3 = self.patch_file.read_text(encoding="utf-8")
        self.assertNotIn(self.writer.START, text3)
        self.assertIn("llm-pi-ai-existing", text3)

    def test_missing_dsh_raises_clear_error(self):
        self.patch_file.unlink()
        with self.assertRaises(AgentError):
            self.writer.apply(models=["m1"], base_url="http://127.0.0.1:17890",
                              api_key="local", platform_label="Loomy")


# --- Loomy adapter (pure logic; network mocked) -----------------------------

LOOMY_PUBKEY = (
    "MIGfMA0GCSqGSIb3DQEBAQUAA4GNADCBiQKBgQDA1M3urs0WxE2EPknD+ix7A17jhpqbGnFw/pUVjCptn"
    "1a52sfNJz7XU/0QcBKokq2OzvPS9OMGn+CXI7UPYtGRI3zRtp2d0dD5h0WY72F8TFM3fnuQTMztQH6Z"
    "lcEuDdYGDZOQ6xSuHSz2aQOKeK9/30T5I92N2JdVTa+b0k1FNwIDAQAB")
LOOMY_N = int(
    "c0d4cdeeaecd16c44d843e49c3fa2c7b035ee3869a9b1a7170fe95158c2a6d9f56b9dac7cd273ed753"
    "fd107012a892ad8ecef3d2f4e3069fe09723b50f62d191237cd1b69d9dd1d0f9874598ef617c4c"
    "53377e7b904ccced407e9995c12e0dd6060d9390eb14ae1d2cf669038a78af7fdf44f923dd8dd8"
    "97554daf9bd24d4537", 16)
LOOMY_D = int(
    "af3df634aee935828acbdeeb9ccdf3b48b98a57fc36ba7b966ae0680c1942171c818396a90d7d4b5"
    "4ddfd31b76e979fb7ea83750053b78debcf5bdfea30ff450b5a12b5e1a90d864bab9fc09b53d399"
    "c0e7fe1f58152ea2d07c4fb3941f8f4603b08d5d6057c91f8e434cff70f994e14735e60ecbecfd"
    "68459afe96bad9bc309", 16)


class TestLoomyAdapter(unittest.TestCase):
    def setUp(self) -> None:
        self.cfg = _merge(DEFAULTS, {"platform": "loomy", "platform_label": "Loomy",
                                     "upstream": {"base_url": "https://loomyad.xunfei.cn/api/v1"}})
        self.provider = make_provider(self.cfg)

    def test_factory_and_capabilities(self):
        self.assertIsInstance(self.provider, loomy_mod.LoomyProvider)
        self.assertEqual(self.provider.capabilities(), {
            "password_login": True, "sms_login": True, "register": True,
            "set_password": True, "checkin": True})

    def test_rsa_encrypt_roundtrip(self):
        import base64
        cipher = loomy_mod.rsa_encrypt(LOOMY_PUBKEY, "s3cret-pass")
        block = pow(int.from_bytes(base64.b64decode(cipher), "big"), LOOMY_D, LOOMY_N)
        raw = block.to_bytes((LOOMY_N.bit_length() + 7) // 8, "big")
        self.assertTrue(raw.startswith(b"\x00\x02"))
        self.assertTrue(raw.endswith(b"\x00s3cret-pass"))

    def test_signature_and_envelope(self):
        body = '{"base":{"appid":"GM3LOOMY"},"param":{}}'
        sts = loomy_mod.string_to_sign(method="POST", path="/login/account/getPuKey",
                                       body=body, date="Wed, 01 Jan 2026 00:00:00 GMT",
                                       nonce="n-1")
        self.assertEqual(len(sts.split("\n")), 9)
        headers = loomy_mod.build_headers("ak", "sk", method="POST",
                                          path="/login/account/getPuKey", body=body)
        self.assertTrue(headers["Authorization"].startswith("account ak:"))
        self.assertTrue(headers["Content-MD5"])

        captured = []

        def fake_request(method, url, *, headers=None, body=None, timeout=30.0):
            captured.append((method, url, headers, body))
            return 200, {}, json.dumps({"code": "000000", "data": {}}).encode()

        ident = loomy_mod.new_identity()
        with mock.patch.object(loomy_mod.net, "request", fake_request):
            self.provider._acct_call("/login/account/getPuKey", {}, ident)
            self.provider._acct_call("/login/account/getPuKey", {}, ident)
        self.assertEqual(len(captured), 2)
        bodies = [json.loads(c[3].decode("utf-8")) for c in captured]
        self.assertEqual(bodies[0]["base"]["appid"], "GM3LOOMY")
        self.assertEqual(bodies[0]["base"]["devid"], ident["devid"])
        self.assertEqual(bodies[0]["param"], {})
        self.assertNotEqual(bodies[0]["base"]["traceid"], bodies[1]["base"]["traceid"])
        self.assertEqual(captured[0][1], "https://account.xfinfr.com/login/account/getPuKey")

    def test_auth_headers_include_all_required_fields(self):
        class Acc:
            token = "sess-1"
            identity = {}

        headers = self.provider.auth_headers(Acc())
        self.assertEqual(headers["Authorization"], "Bearer sess-1")
        self.assertEqual(headers["token"], "sess-1")
        self.assertTrue(headers["traceparent"].startswith("00-"))
        self.assertEqual(headers["loomy-version"], "0.9.38")

    def test_checkin_claim_and_friendly_error(self):
        class Acc:
            token = "sess-1"

        calls = []

        def fake_json(method, url, *, headers=None, body=None, timeout=30.0):
            calls.append((method, url, body))
            if url.endswith("points-summary"):
                return 200, {}, {"success": True, "data": {
                    "permanent": 10, "daily": 90,
                    "dailyCheckIn": {"status": "available", "amount": 100,
                                     "businessDate": "2000-01-01"}}}
            return 200, {}, {"success": True, "data": {
                "dailyCheckIn": {"status": "claimed", "amount": 100,
                                 "businessDate": "2000-01-01"}}}

        with mock.patch.object(loomy_mod.net, "request_json", fake_json):
            result = self.provider.checkin(Acc())
        self.assertTrue(result["claimed"])
        self.assertEqual(result["amount"], 100)
        self.assertEqual(result["quota"]["available"], 100)
        self.assertEqual(len(calls), 2)

        def rejected(method, url, *, headers=None, body=None, timeout=30.0):
            if url.endswith("points-summary"):
                return 200, {}, {"success": True, "data": {
                    "dailyCheckIn": {"status": "available", "amount": 100}}}
            return 403, {}, {"success": False,
                             "message": "FREE_REWARD_REJECTED: 当前账号暂不满足领取条件"}

        with mock.patch.object(loomy_mod.net, "request_json", rejected):
            bad = self.provider.checkin(Acc())
        self.assertFalse(bad["ok"])
        self.assertEqual(bad["error"], "当前账号暂不满足领取条件")


class FakeLoginProvider(Provider):
    name = "fake-login"

    def capabilities(self):
        return {"password_login": True, "sms_login": True, "register": True,
                "set_password": True, "checkin": True}

    def send_sms(self, purpose, phone, identity=None):
        return {"msgid": "msg-1", "identity": identity or {"devid": "web-test"}}

    def submit_sms(self, purpose, phone, code, msgid, password="", identity=None):
        if code != "123456":
            raise loomy_mod.ProviderError("验证码不正确")
        return {"token": "sess-new", "label": "138****0000", "name": phone,
                "identity": identity}

    def fetch_models(self, account):
        return [{"id": "m-1", "object": "model", "owned_by": "fake"}]

    def checkin(self, account):
        return {"ok": True, "claimed": True, "status": "claimed", "amount": 100,
                "business_date": "2000-01-01"}


class TestConsoleApi(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.cfg = _merge(DEFAULTS, {"platform": "fake", "platform_label": "Fake",
                                     "log_dir": str(self.dir / "logs"),
                                     "auto_checkin": False})
        self.store = Store(self.dir / "accounts.json", self.cfg)
        self.store.set_token("tok-a", "a", "acc-a")
        self.store.set_token("tok-b", "b", "acc-b")
        self.srv = console_mod.ConsoleServer(("127.0.0.1", 0), self.cfg, self.store)

    def tearDown(self) -> None:
        self.srv.server_close()
        self.tmp.cleanup()

    def test_status_lists_pool_and_strategy(self):
        payload = console_mod.status_payload(self.srv)
        self.assertEqual([a["name"] for a in payload["accounts"]], ["acc-a", "acc-b"])
        self.assertEqual(payload["strategy"], "balance")
        self.assertFalse(payload["accounts"][0]["active"])
        console_mod.api_accounts_active(self.srv, {"name": "acc-b"})
        console_mod.api_strategy(self.srv, {"strategy": "lru"})
        payload = console_mod.status_payload(self.srv)
        self.assertEqual(payload["active"], "acc-b")
        self.assertEqual(payload["strategy"], "lru")
        self.assertTrue(payload["accounts"][1]["active"])
        console_mod.api_account_remove(self.srv, {"name": "acc-a"})
        self.assertEqual([a.name for a in self.store.accounts], ["acc-b"])

    def test_sms_flow_and_cooldown(self):
        fake = FakeLoginProvider(self.cfg)
        with mock.patch.object(console_mod, "make_provider", return_value=fake), \
                mock.patch.object(console_mod, "_refresh_models", return_value=[{"id": "m-1"}]):
            sent = console_mod.api_sms_send(self.srv, {"purpose": "register", "phone": "13800000000"})
            self.assertTrue(sent["ok"])
            with self.assertRaises(ValueError) as ctx:
                console_mod.api_sms_send(self.srv, {"purpose": "register", "phone": "13800000000"})
            self.assertIn("频繁", str(ctx.exception))
            # wrong code keeps the pending session so the user can retry
            with self.assertRaises(ValueError):
                console_mod.api_sms_submit(self.srv, {
                    "purpose": "register", "phone": "13800000000", "code": "000000",
                    "password": "secret1"})
            ok = console_mod.api_sms_submit(self.srv, {
                "purpose": "register", "phone": "13800000000", "code": "123456",
                "password": "secret1"})
            self.assertTrue(ok["ok"])
            self.assertEqual(ok["account"]["name"], "13800000000")
            self.assertEqual(self.store.find("13800000000").token, "sess-new")
            self.assertEqual(self.store.find("13800000000").identity.get("devid"), "web-test")

    def test_checkin_api_updates_account(self):
        fake = FakeLoginProvider(self.cfg)
        with mock.patch.object(console_mod, "make_provider", return_value=fake):
            result = console_mod.api_checkin(self.srv, {"name": "acc-a"})
        self.assertTrue(result["ok"])
        self.assertEqual(result["results"][0]["name"], "acc-a")
        self.assertTrue(result["results"][0]["claimed"])
        acc = self.store.find("acc-a")
        self.assertEqual(acc.daily_checkin_amount, 100)
        self.assertEqual(acc.daily_checkin_status, "claimed")


class TestOtherAdapters(unittest.TestCase):
    """Reference adapters ported from open-source bridges (offline tests)."""

    def test_factory_and_urls(self):
        cases = {
            "qwen": ("mb.qwen", "QwenProvider", "https://portal.qwen.ai/v1/models"),
            "kimi": ("mb.kimi", "KimiProvider", "https://api.kimi.com/coding/v1/models"),
            "iflow": ("mb.iflow", "IflowProvider", "https://apis.iflow.cn/v1/models"),
            "zcode": ("mb.zcode", "ZcodeProvider", "https://open.bigmodel.cn/api/paas/v4/models"),
            "trae": ("mb.trae", "TraeProvider", "http://127.0.0.1:7864/v1/models"),
        }
        for platform, (mod, cls, models_url) in cases.items():
            with self.subTest(platform=platform):
                cfg = _merge(DEFAULTS, {"platform": platform, "upstream": {"base_url": ""}})
                provider = make_provider(cfg)
                self.assertEqual(provider.__class__.__name__, cls)
                self.assertEqual(provider.__module__, mod)
                self.assertEqual(provider.models_url(), models_url)
                self.assertTrue(provider.chat_url().endswith("/chat/completions"))
                self.assertFalse(provider.capabilities().get("password_login"))
                self.assertFalse(provider.capabilities().get("checkin"))

    def test_qwen_headers_and_device_login(self):
        from mb import oauth
        from mb.qwen import QwenProvider
        cfg = _merge(DEFAULTS, {"platform": "qwen"})
        p = QwenProvider(cfg)
        acc = Account(name="q-1", token="acc-tok")
        hdrs = p.auth_headers(acc)
        self.assertEqual(hdrs["Authorization"], "Bearer acc-tok")
        self.assertEqual(hdrs["X-DashScope-AuthType"], "qwen-oauth")
        self.assertEqual(hdrs["X-DashScope-CacheControl"], "enable")
        self.assertIn("QwenCode/", hdrs["X-DashScope-UserAgent"])
        self.assertTrue(p.capabilities()["device_login"])

        dc = {"device_code": "dc-1", "user_code": "ABCD-1234",
              "verification_uri_complete": "https://chat.qwen.ai/authorize?uc=ABCD-1234",
              "code_verifier": "verifier-1", "interval": 5, "expires_in": 300}
        with mock.patch.object(oauth, "device_code_start", return_value=dc), \
                mock.patch.object(oauth, "device_code_poll", return_value=(
                    {"access_token": "tok-q", "refresh_token": "ref-q",
                     "expires_in": 3600, "resource_url": "https://portal.qwen.ai/v1"}, None)):
            started = p.start_device_login()
            self.assertEqual(started["user_code"], "ABCD-1234")
            self.assertTrue(started["auth_url"].startswith("https://chat.qwen.ai/"))
            logged = p.poll_device_login(started["device_code"], started["code_verifier"])
            self.assertEqual(logged["token"], "tok-q")
            self.assertEqual(logged["identity"]["refresh_token"], "ref-q")

        # renew uses the stored refresh_token
        acc.identity = {"refresh_token": "ref-q"}
        with mock.patch.object(oauth, "oauth_request", return_value=(
                200, {}, json.dumps({"access_token": "tok-q2", "refresh_token": "ref-q2"}).encode())):
            self.assertTrue(p.renew(acc))
        self.assertEqual(acc.token, "tok-q2")
        self.assertEqual(acc.identity["refresh_token"], "ref-q2")

    def test_kimi_headers_and_device_login(self):
        from mb import oauth
        from mb.kimi import KimiProvider
        cfg = _merge(DEFAULTS, {"platform": "kimi"})
        p = KimiProvider(cfg)
        acc = Account(name="k-1", token="k-tok")
        hdrs = p.auth_headers(acc)
        self.assertEqual(hdrs["Authorization"], "Bearer k-tok")
        self.assertEqual(hdrs["X-Msh-Platform"], "model-bridge")
        self.assertTrue(hdrs["X-Msh-Device-Id"].startswith("mb-"))
        self.assertEqual(hdrs["X-Msh-Device-Id"], p.auth_headers(acc)["X-Msh-Device-Id"])
        dc = {"device_code": "dk-1", "user_code": "KIMI-1",
              "verification_uri_complete": "https://auth.kimi.com/device",
              "code_verifier": "v-1", "interval": 5, "expires_in": 900}
        with mock.patch.object(oauth, "device_code_start", return_value=dc), \
                mock.patch.object(oauth, "device_code_poll", return_value=(
                    {"access_token": "tok-k", "refresh_token": "ref-k", "expires_in": 3600}, None)):
            started = p.start_device_login()
            logged = p.poll_device_login(started["device_code"], started["code_verifier"])
            self.assertEqual(logged["token"], "tok-k")
            self.assertTrue(logged["identity"]["device_id"].startswith("mb-"))

    def test_iflow_and_zcode_capabilities(self):
        from mb.iflow import IflowProvider
        from mb.zcode import ZcodeProvider
        for cls, platform, ua in ((IflowProvider, "iflow", "iFlow-Cli"),
                                  (ZcodeProvider, "zcode", None)):
            p = cls(_merge(DEFAULTS, {"platform": platform}))
            acc = Account(name="x", token="t")
            hdrs = p.auth_headers(acc)
            self.assertEqual(hdrs["Authorization"], "Bearer t")
            if ua:
                self.assertEqual(hdrs["User-Agent"], ua)
            self.assertFalse(p.capabilities()["device_login"])

    def test_device_code_poll_handles_pending_and_success(self):
        from mb import oauth
        calls = {"n": 0}

        def fake_request(method, url, *, form=None, headers=None, timeout=30.0):
            calls["n"] += 1
            if calls["n"] == 1:
                return 400, {}, b'{"error":"authorization_pending"}'
            return 200, {}, b'{"access_token":"tok","refresh_token":"ref","expires_in":3600}'

        with mock.patch.object(oauth, "oauth_request", side_effect=fake_request), \
                mock.patch.object(oauth.time, "sleep"):
            tokens, err = oauth.device_code_poll("https://example.com/token",
                                                 device_code="dc", max_wait=30)
        self.assertIsNone(err)
        self.assertEqual(tokens["access_token"], "tok")
        self.assertEqual(calls["n"], 2)


class TestDeviceLoginApi(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.cfg = _merge(DEFAULTS, {"platform": "qwen", "platform_label": "Qwen",
                                     "log_dir": str(self.dir / "logs"),
                                     "auto_checkin": False})
        self.store = Store(self.dir / "accounts.json", self.cfg)
        self.srv = console_mod.ConsoleServer(("127.0.0.1", 0), self.cfg, self.store)

    def tearDown(self) -> None:
        self.srv.server_close()
        self.tmp.cleanup()

    def test_device_login_start_and_poll(self):
        fake = FakeLoginProvider(self.cfg)
        caps = dict(fake.capabilities())
        caps["device_login"] = True
        fake.capabilities = lambda: caps
        fake.start_device_login = lambda: {
            "auth_url": "https://chat.qwen.ai/authorize",
            "user_code": "WXYZ-1234", "device_code": "dc-1",
            "code_verifier": "cv-1", "expires_in": 300}
        fake.poll_device_login = lambda dc, cv: {
            "token": "tok-device", "label": "Qwen", "name": "qwen-user",
            "identity": {"refresh_token": "ref-1"}}
        with mock.patch.object(console_mod, "make_provider", return_value=fake), \
                mock.patch.object(console_mod, "_refresh_models", return_value=[{"id": "qwen3-coder-plus"}]):
            started = console_mod.api_device_login_start(self.srv, {})
            self.assertTrue(started["ok"])
            self.assertEqual(started["user_code"], "WXYZ-1234")
            done = console_mod.api_device_login_poll(self.srv, {})
            self.assertTrue(done["ok"])
            self.assertEqual(done["account"]["name"], "qwen-user")
            self.assertEqual(self.store.find("qwen-user").token, "tok-device")
            with self.assertRaises(ValueError):
                console_mod.api_device_login_poll(self.srv, {})


if __name__ == "__main__":
    unittest.main()
