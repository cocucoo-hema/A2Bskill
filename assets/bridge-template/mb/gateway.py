"""OpenAI-compatible gateway — the only thing B-end agents talk to.

Responsibilities:
* authenticate the local client (optional gateway_api_key);
* pick one of the user's own accounts (strategy / manual pin) and pace
  requests per account (guard.py) so the A-end never sees a burst;
* attach the A-end credential and forward /v1/models + /v1/chat/completions;
* classify upstream failures per account: 401/403 login lost (skip account),
  402 quota (cool down), 429 throttle (short backoff), others pass through;
* log model / tokens / latency for every request;
* optional keeper thread: daily check-in when the A-end supports it.

Only the OpenAI-compatible wire protocol (``/v1/models`` + ``/v1/chat/completions``)
is exposed; every B-end writer in ``agents.py`` speaks that protocol.
"""

from __future__ import annotations

import json
import signal
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from . import __version__, net
from .checkin import run_checkin
from .guard import GuardError, RateGuard
from .providers import AuthExpired, Provider, ProviderError

_LOG_LOCK = threading.Lock()


class GatewayServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, addr: Tuple[str, int], cfg: Dict[str, Any], store: Any,
                 provider: Provider, guard: Optional[RateGuard] = None):
        super().__init__(addr, Handler)
        self.cfg = cfg
        self.store = store
        self.provider = provider
        self._guards: Dict[str, RateGuard] = {}
        self._guards_lock = threading.Lock()
        self.models_cache: Dict[str, Any] = {"ts": 0.0, "data": []}
        self.log_path = Path(cfg.get("log_dir") or "logs") / "gateway.log"
        if guard is not None:                       # tests may inject a shared guard
            self._guards["*"] = guard

    def guard_for(self, name: str) -> RateGuard:
        with self._guards_lock:
            guard = self._guards.get("*") or self._guards.get(name)
            if guard is None:
                guard = RateGuard(self.cfg)
                self._guards[name] = guard
            return guard


def log_line(path: Path, text: str) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with _LOG_LOCK:
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(time.strftime("[%Y-%m-%d %H:%M:%S] ") + text + "\n")
    except OSError:
        pass


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "model-bridge/" + __version__

    # ---------------------------------------------------------- helpers
    @property
    def srv(self) -> GatewayServer:
        return self.server  # type: ignore[return-value]

    def log_message(self, fmt: str, *args: Any) -> None:
        return                                          # access log handled in _log_chat

    def _json(self, status: int, payload: Any, extra_headers: Optional[Dict[str, str]] = None) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        for key, value in (extra_headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        try:
            self.wfile.write(raw)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _error(self, status: int, message: str, etype: str = "api_error",
               code: Any = None, extra_headers: Optional[Dict[str, str]] = None) -> None:
        self._json(status, {"error": {"message": message, "type": etype,
                                      "code": code if code is not None else status}},
                   extra_headers=extra_headers)

    def _read_body(self) -> bytes:
        length = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(length) if length > 0 else b""

    def _client_ok(self) -> bool:
        key = str(self.srv.cfg.get("gateway_api_key") or "").strip()
        if not key:
            return True
        auth = self.headers.get("Authorization") or ""
        token = auth[7:].strip() if auth.lower().startswith("bearer ") else (self.headers.get("x-api-key") or "").strip()
        return token == key

    def _console_url(self) -> str:
        cfg = self.srv.cfg
        host = str(cfg.get("host") or "127.0.0.1")
        if host in ("0.0.0.0", "::"):
            host = "127.0.0.1"
        return f"http://{host}:{int(cfg.get('console_port') or 17891)}"

    def _log_chat(self, model: str, status: int, started: float, body: bytes = b"",
                  usage: Optional[Dict[str, Any]] = None, note: str = "") -> None:
        if not self.srv.cfg.get("log_requests", True):
            return
        latency = int((time.time() - started) * 1000)
        returned = ""
        if usage is None and body:
            try:
                obj = json.loads(body.decode("utf-8"))
                if isinstance(obj, dict):
                    usage = obj.get("usage") if isinstance(obj.get("usage"), dict) else None
                    returned = str(obj.get("model") or "")
            except Exception:                           # noqa: BLE001
                pass
        tokens = ""
        if isinstance(usage, dict):
            tokens = f" in={usage.get('prompt_tokens')} out={usage.get('completion_tokens')}"
        extra = f" upstream_model={returned}" if returned and returned != model else ""
        tail = f" note={note}" if note else ""
        log_line(self.srv.log_path,
                 f"POST /v1/chat/completions model={model} status={status} "
                 f"latency_ms={latency}{tokens}{extra}{tail}")

    # ------------------------------------------------------------- GET
    def do_GET(self) -> None:                           # noqa: N802
        path = self.path.split("?")[0]
        if path in ("/health", "/v1/models"):
            self.srv.store.refresh_if_changed()
        if path == "/health":
            accounts = self.srv.store.accounts
            usable = [a for a in accounts if a.token and not a.auth_failed and not a.expired]
            primary = self.srv.store.account
            return self._json(200, {
                "ok": True,
                "service": "model-bridge-gateway",
                "version": __version__,
                "platform": self.srv.cfg.get("platform"),
                "accounts_total": len(accounts),
                "accounts_usable": len(usable),
                "account": {"logged_in": primary.logged_in, "expired": primary.expired},
                "checkin_supported": bool(self.srv.provider.capabilities().get("checkin")),
            })
        if path == "/v1/models":
            if not self._client_ok():
                return self._error(401, "网关 API Key 不正确", "authentication_error")
            result = self._models()
            if isinstance(result, tuple):
                return self._error(result[0], result[1],
                                   "authentication_error" if result[0] in (401, 403) else "upstream_error")
            return self._json(200, {"object": "list", "data": result})
        return self._error(404, "未知路径：" + path, "not_found")

    def _models(self) -> Any:
        cache = self.srv.models_cache
        now = time.time()
        if cache["data"] and now - cache["ts"] < 60:
            return cache["data"]
        store = self.srv.store
        tried: set = set()
        last_auth_error = ""
        last_other_error = ""
        while True:
            acc = store.pick(exclude=tried)
            if acc is None:
                break
            tried.add(acc.name)
            try:
                data = self.srv.provider.fetch_models(acc)
            except AuthExpired as exc:
                acc.auth_failed = True
                acc.last_error = str(exc)
                store.save()
                last_auth_error = str(exc)
                continue
            except (ProviderError, net.NetworkError) as exc:
                last_other_error = str(exc)
                continue
            cache["ts"] = now
            cache["data"] = data
            return data
        if not any(a.token for a in store.accounts):
            return (401, f"尚未登录：请打开控制台 {self._console_url()} 录入上游凭据")
        if last_auth_error or not store.pick():
            if store.wait_seconds() > 0 and not last_auth_error:
                return (429, "所有账号都在冷却/限流退避中，请稍后重试")
            return (401, f"上游登录态失效：{last_auth_error or '所有账号均不可用'}，请打开控制台 {self._console_url()} 重新登录")
        return (502, f"获取模型列表失败：{last_other_error or '未知错误'}")

    # ------------------------------------------------------------ POST
    def do_POST(self) -> None:                          # noqa: N802
        path = self.path.split("?")[0]
        if path == "/v1/chat/completions":
            return self._chat()
        return self._error(404, "未知路径：" + path, "not_found")

    # -------------------------------------------------------- chat path
    def _maybe_renew(self, account: Any) -> None:
        """Refresh an OAuth token shortly before expiry (best effort, throttled).

        Only applies when ``account.identity`` carries ``expires_in`` +
        ``obtained_at`` and the provider implements ``renew``. Called at most
        once per 5 minutes per account so a failing refresh cannot hammer the
        upstream.
        """
        identity = getattr(account, "identity", None) or {}
        try:
            expires_in = float(identity.get("expires_in") or 0)
            obtained_at = float(identity.get("obtained_at") or 0)
        except (TypeError, ValueError):
            return
        if expires_in <= 0 or obtained_at <= 0:
            return
        now = time.time()
        if now - obtained_at < expires_in - 300:
            return
        if now - float(identity.get("last_renew_attempt") or 0) < 300:
            return
        identity["last_renew_attempt"] = now
        try:
            if self.srv.provider.renew(account):
                account.expire_at = 0.0
                account.auth_failed = False
                account.last_error = ""
                self.srv.store.save()
        except Exception as exc:                            # noqa: BLE001
            account.last_error = f"自动续期失败：{exc}"

    def _acquire_account(self, store: Any, tried: set,
                         wait_hint: float) -> Tuple[Any, Any, float]:
        """Pick + pace the next untried account → ``(account, guard, wait_hint)``."""
        while True:
            acc = store.pick(exclude=tried)
            if acc is None:
                return None, None, wait_hint
            tried.add(acc.name)
            self._maybe_renew(acc)
            candidate = self.srv.guard_for(acc.name)
            try:
                candidate.acquire()
            except GuardError as exc:
                wait_hint = max(wait_hint, exc.retry_after)
                continue
            return acc, candidate, wait_hint

    def _cooling_is_quota(self, store: Any) -> bool:
        """True when every cooling account is paused for quota (402), not 429."""
        now = time.time()
        cooling = [a for a in store.accounts
                   if a.token and not a.auth_failed and not a.expired and a.cooling]
        return bool(cooling) and all(
            a.cooldown_until > now and a.rate_limit_until <= now for a in cooling)

    def _chat(self) -> None:
        started = time.time()
        if not self._client_ok():
            return self._error(401, "网关 API Key 不正确", "authentication_error")
        raw = self._read_body()
        try:
            payload = json.loads(raw.decode("utf-8") or "{}")
            if not isinstance(payload, dict):
                raise ValueError("body 必须是 JSON 对象")
        except Exception as exc:                        # noqa: BLE001
            return self._error(400, f"请求体不是合法 JSON：{exc}", "invalid_request_error")
        model = str(payload.get("model") or "")
        if not model:
            return self._error(400, "缺少 model 字段", "invalid_request_error")

        store = self.srv.store
        store.refresh_if_changed()
        tried: set = set()
        wait_hint = 0.0
        failures: list = []
        while True:
            account, guard, wait_hint = self._acquire_account(store, tried, wait_hint)
            if account is None:
                break
            account.last_used = time.time()
            failure = self._forward(account, guard, raw, payload, model, started)
            if failure is None:
                return                                      # response already written
            failures.append(failure)

        # no account could serve this request — explain why
        logged = [a for a in store.accounts if a.token]
        if not logged:
            return self._error(401, f"尚未登录：请打开控制台 {self._console_url()} 录入上游凭据")
        healthy = [a for a in logged if not a.auth_failed and not a.expired]
        if not healthy:
            return self._error(401, f"所有账号登录态失效，请打开控制台 {self._console_url()} 重新登录")
        if not failures:
            wait = max(wait_hint, store.wait_seconds(), 1.0)
            if self._cooling_is_quota(store):
                return self._error(402, "所有账号额度不足（冷却中），请稍后重试", "insufficient_quota",
                                   extra_headers={"Retry-After": str(max(1, int(wait + 0.999)))})
            return self._error(429, "所有账号都在冷却/限流退避中，请稍后重试", "rate_limit_error",
                               extra_headers={"Retry-After": str(max(1, int(wait + 0.999)))})
        rate_failures = [f for f in failures if f.get("status") == 429]
        if rate_failures:
            wait = max([f.get("retry_after", 0) for f in rate_failures]
                       + [wait_hint, store.wait_seconds(), 1.0])
            return self._error(429, "所有账号都在限流退避中，请稍后重试", "rate_limit_error",
                               extra_headers={"Retry-After": str(max(1, int(wait + 0.999)))})
        last = failures[-1]
        if last.get("raw") is not None:
            return self._send_raw(last["status"], last["raw"])
        return self._error(last["status"], last.get("message", ""),
                           last.get("type", "api_error"),
                           extra_headers=last.get("extra_headers"))

    def _forward(self, account: Any, guard: RateGuard, raw: bytes,
                 payload: Dict[str, Any], model: str, started: float) -> Optional[Dict[str, Any]]:
        """One upstream attempt. ``None`` = response written; dict = fail over."""
        try:
            body, extra_headers = self.srv.provider.prepare_chat(payload)
            raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers = {
                "Content-Type": "application/json",
                "Accept": "text/event-stream" if payload.get("stream") else "application/json",
            }
            headers.update(self.srv.provider.auth_headers(account))
            headers.update(extra_headers)
            req = urllib.request.Request(self.srv.provider.chat_url(), data=raw,
                                         method="POST", headers=headers)
            timeout = float(self.srv.cfg.get("timeout") or 600)
            try:
                resp = urllib.request.urlopen(req, timeout=timeout)
            except urllib.error.HTTPError as exc:
                return self._upstream_failure(exc, account, guard, model, started)
            except Exception as exc:                    # noqa: BLE001
                self._log_chat(model, 0, started, note=f"connect_error={exc}")
                self._error(502, f"连接上游失败：{exc}", "upstream_error")
                return None
            with resp:
                status = resp.status
                if payload.get("stream"):
                    self._relay_stream(resp, guard, model, started)
                    return None
                body = resp.read()
                guard.note_success()
                self._log_chat(model, status, started, body)
                try:
                    body = json.dumps(self.srv.provider.parse_chat(
                        json.loads(body.decode("utf-8")), model),
                        ensure_ascii=False).encode("utf-8")
                except Exception:                                   # noqa: BLE001
                    pass  # 上游响应不是合法 JSON：原样透传，交给 B 端判断
                self.send_response(status)
                self.send_header("Content-Type", resp.headers.get("Content-Type") or "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                try:
                    self.wfile.write(body)
                except (BrokenPipeError, ConnectionResetError):
                    pass
                return None
        finally:
            guard.release()

    def _send_raw(self, status: int, raw: bytes) -> None:
        body = raw or json.dumps({"error": {"message": f"上游错误（HTTP {status}）"}}).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _upstream_failure(self, exc: "urllib.error.HTTPError", account: Any, guard: RateGuard,
                          model: str, started: float) -> Dict[str, Any]:
        status = int(exc.code)
        raw = b""
        try:
            raw = exc.read()
        except Exception:                               # noqa: BLE001
            pass
        store = self.srv.store
        if status in (401, 403):
            msg = f"上游登录态失效（HTTP {status}），请打开控制台 {self._console_url()} 重新登录"
            account.auth_failed = True
            account.last_error = msg
            store.save()
            self._log_chat(model, status, started, note=f"auth_expired account={account.name}")
            return {"status": 401, "message": msg, "type": "authentication_error"}
        if status == 402:
            cooldown = float(self.srv.cfg.get("quota_cooldown_seconds") or 300)
            account.cooldown_until = time.time() + cooldown
            account.last_error = "上游额度不足（HTTP 402）"
            store.save()
            self._log_chat(model, status, started, note=f"quota_exhausted account={account.name}")
            return {"status": 402, "message": "上游额度不足（HTTP 402）", "type": "insufficient_quota"}
        if status == 429:
            retry_after = 0.0
            try:
                retry_after = float(exc.headers.get("Retry-After") or 0)
            except Exception:                           # noqa: BLE001
                retry_after = 0.0
            delay = guard.note_rate_limited(retry_after)
            account.rate_limit_until = time.time() + delay
            account.last_error = f"上游限流（HTTP 429），退避 {int(delay + 0.999)} 秒"
            store.save()
            self._log_chat(model, status, started, note=f"rate_limited backoff={delay:.1f}s account={account.name}")
            return {"status": 429, "retry_after": delay,
                    "message": f"上游限流（HTTP 429），已短暂退避 {int(delay + 0.999)} 秒",
                    "type": "rate_limit_error"}
        # anything else: pass the upstream error through untouched
        self._log_chat(model, status, started)
        return {"status": status, "raw": raw}

    def _relay_stream(self, resp: Any, guard: RateGuard, model: str, started: float) -> None:
        self.send_response(resp.status)
        self.send_header("Content-Type", resp.headers.get("Content-Type") or "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        usage: Optional[Dict[str, Any]] = None
        try:
            while True:
                line = resp.readline()
                if not line:
                    break
                if line.startswith(b"data:") and b'"usage"' in line:
                    chunk = line[5:].strip()
                    if chunk and chunk != b"[DONE]":
                        try:
                            obj = json.loads(chunk.decode("utf-8"))
                            if isinstance(obj, dict) and isinstance(obj.get("usage"), dict):
                                usage = obj["usage"]
                        except Exception:               # noqa: BLE001
                            pass
                self.wfile.write(line)
                self.wfile.flush()
            guard.note_success()
        except (BrokenPipeError, ConnectionResetError):
            pass
        self._log_chat(model, resp.status, started, usage=usage, note="stream")


# ------------------------------------------------------------ keeper (check-in)


def _keeper_loop(server: GatewayServer, stop: threading.Event) -> None:
    """Once an hour: daily check-in for accounts whose A-end supports it.

    The config file is re-read every cycle so toggling ``auto_checkin`` in the
    console takes effect without restarting the gateway.
    """
    provider = server.provider
    if not provider.capabilities().get("checkin"):
        return
    from .config import load_config                         # noqa: PLC0415
    while not stop.is_set():
        cfg = load_config()
        if cfg.get("auto_checkin"):
            server.store.refresh_if_changed()
            for acc in list(server.store.accounts):
                if not acc.token or acc.auth_failed or acc.expired:
                    continue
                result = run_checkin(provider, acc, cfg)
                if result.get("claimed"):
                    log_line(server.log_path,
                             f"[签到] {acc.name} 已领取每日奖励 +{result.get('amount')}")
                elif result.get("error") and not result.get("throttled"):
                    log_line(server.log_path,
                             f"[签到] {acc.name} 未领取：{result.get('error')}（{cfg.get('checkin_retry_seconds')}s 内不重试）")
                quota = result.get("quota")
                if isinstance(quota, dict) and any(v is not None for v in quota.values()):
                    acc.quota = quota
                    acc.quota_updated_at = int(time.time())
            try:
                server.store.save()
            except Exception:                               # noqa: BLE001
                pass
        if stop.wait(3600):
            break


def make_server(cfg: Dict[str, Any], store: Any, provider: Provider,
                guard: Optional[RateGuard] = None, port: Optional[int] = None) -> GatewayServer:
    host = str(cfg.get("host") or "127.0.0.1")
    bind_port = int(port if port is not None else (cfg.get("port") or 17890))
    return GatewayServer((host, bind_port), cfg, store, provider, guard)


def serve_gateway(cfg: Dict[str, Any], store: Any, provider: Provider,
                  guard: Optional[RateGuard] = None) -> None:
    server = make_server(cfg, store, provider, guard)
    log_line(server.log_path,
             f"gateway 启动 → http://{cfg.get('host')}:{server.server_address[1]}  "
             f"platform={cfg.get('platform')}  账号 {len(store.accounts)} 个")
    stop = threading.Event()
    keeper = threading.Thread(target=_keeper_loop, args=(server, stop), daemon=True)
    keeper.start()

    def _stop(*_args: Any) -> None:
        raise KeyboardInterrupt

    try:
        signal.signal(signal.SIGTERM, _stop)
    except Exception:                                   # noqa: BLE001
        pass
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        server.server_close()
