"""Local setup console — the page the user opens to finish everything.

It never asks the agent to type secrets: the user types/pastes them into this
page themselves; the page talks to the A-end on 127.0.0.1, stores the resulting
session locally (accounts.json, 0600), lists the models the A-end actually
returns, writes the B-end config with one click and runs the verification
through the local gateway.

Optional features are capability-driven (``provider.capabilities()``): login
by password, SMS login / phone registration / set-password, and daily check-in
only show up when the A-end adapter says it supports them.  SMS codes are
typed by the user here — the bridge never reads them from anywhere else, and
sending is throttled (60s per phone, 10 min pending window) to avoid hammering
the platform.
"""

from __future__ import annotations

import json
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List, Optional, Tuple

from . import __version__, net
from .agents import AgentError, get_agent, list_agents
from .checkin import run_checkin
from .config import update_config
from .providers import AuthExpired, ProviderError, make_provider

PHONE_RE = re.compile(r"^1\d{10}$")
SMS_COOLDOWN_SECONDS = 60.0
PENDING_TTL_SECONDS = 600.0


def _host(cfg: Dict[str, Any]) -> str:
    host = str(cfg.get("host") or "127.0.0.1")
    return "127.0.0.1" if host in ("0.0.0.0", "::") else host


def gateway_url(cfg: Dict[str, Any]) -> str:
    return f"http://{_host(cfg)}:{int(cfg.get('port') or 17890)}"


def console_url(cfg: Dict[str, Any]) -> str:
    return f"http://{_host(cfg)}:{int(cfg.get('console_port') or 17891)}"


def _service() -> Any:
    try:
        import service as service_ctl                       # noqa: PLC0415
        return service_ctl
    except Exception:                                       # noqa: BLE001
        return None


class ConsoleServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, addr: Tuple[str, int], cfg: Dict[str, Any], store: Any):
        super().__init__(addr, ConsoleHandler)
        self.cfg = cfg
        self.store = store
        self.models: Dict[str, Any] = {"ts": 0.0, "data": [], "attempt_at": 0.0}
        self.lock = threading.Lock()
        self.pending_sms: Dict[str, Dict[str, Any]] = {}
        self.sms_sent_at: Dict[str, float] = {}
        self.pending_device: Dict[str, Any] = {}


# ---------------------------------------------------------------- helpers


def gateway_health(cfg: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    try:
        code, _headers, obj = net.request_json("GET", gateway_url(cfg) + "/health", timeout=2)
        if code == 200 and isinstance(obj, dict) and obj.get("ok"):
            return obj
    except Exception:                                       # noqa: BLE001
        pass
    return None


def _public_accounts(srv: ConsoleServer) -> List[Dict[str, Any]]:
    return [dict(acc.public(), active=(acc.name == srv.store.active))
            for acc in srv.store.accounts]


def _caps(srv: ConsoleServer) -> Dict[str, bool]:
    try:
        return make_provider(srv.cfg).capabilities()
    except Exception:                                       # noqa: BLE001
        return {"device_login": False, "password_login": False,
                "sms_login": False, "register": False,
                "set_password": False, "checkin": False}


def status_payload(srv: ConsoleServer) -> Dict[str, Any]:
    cfg = srv.cfg
    gw = gateway_url(cfg)
    srv.store.refresh_if_changed()
    # Lazy first fill: a logged-in account with an empty model list fetches once
    # (throttled to once per 120s so a failing upstream is not hammered).
    if (any(a.token for a in srv.store.accounts) and not srv.models["data"]
            and time.time() - float(srv.models.get("attempt_at") or 0) > 120):
        srv.models["attempt_at"] = time.time()
        try:
            _refresh_models(srv)
        except ValueError:
            pass
    health = gateway_health(cfg)
    service_state: Dict[str, Any] = {}
    svc = _service()
    if svc is not None:
        try:
            service_state = svc.status()
        except Exception:                                   # noqa: BLE001
            service_state = {}
    return {
        "ok": True,
        "version": __version__,
        "platform": cfg.get("platform"),
        "platform_label": cfg.get("platform_label"),
        "gateway_url": gw,
        "gateway_ok": health is not None,
        "accounts": _public_accounts(srv),
        "account": srv.store.account.public(),
        "active": srv.store.active,
        "strategy": srv.store.strategy,
        "capabilities": _caps(srv),
        "auto_checkin": bool(cfg.get("auto_checkin")),
        "models": srv.models["data"],
        "agents": list_agents(base_url=gw),
        "service": service_state,
    }


def _refresh_models(srv: ConsoleServer, account: Any = None) -> List[Dict[str, Any]]:
    account = account or srv.store.account
    if not account.logged_in:
        raise ValueError("尚未登录：请先在 ① 登录或粘贴上游凭据")
    provider = make_provider(srv.cfg)
    try:
        models = provider.fetch_models(account)
    except AuthExpired as exc:
        account.auth_failed = True
        account.last_error = str(exc)
        srv.store.save()
        raise ValueError(f"上游登录态失效：{exc}，请重新登录或录入凭据") from exc
    except (ProviderError, net.NetworkError) as exc:
        account.last_error = str(exc)
        srv.store.save()
        raise ValueError(f"获取模型列表失败：{exc}") from exc
    srv.models = {"ts": time.time(), "data": models, "attempt_at": time.time()}
    account.auth_failed = False
    account.last_error = ""
    # best-effort quota snapshot (None for platforms without quota API)
    try:
        quota = provider.fetch_quota(account)
        if isinstance(quota, dict):
            account.quota = quota
            account.quota_updated_at = int(time.time())
    except Exception:                                       # noqa: BLE001
        pass
    srv.store.save()
    return models


def _refresh_quota(srv: ConsoleServer, provider: Any, account: Any) -> None:
    try:
        quota = provider.fetch_quota(account)
    except Exception:                                       # noqa: BLE001
        return
    if isinstance(quota, dict) and any(v is not None for v in quota.values()):
        account.quota = quota
        account.quota_updated_at = int(time.time())


def _save_login(srv: ConsoleServer, result: Dict[str, Any]) -> Tuple[Any, List[Dict[str, Any]], str]:
    """Persist a login result, then try to fetch models (non-fatal)."""
    account = srv.store.set_token(
        result.get("token", ""), result.get("label", ""), result.get("name", ""),
        identity=result.get("identity"))
    warning = ""
    try:
        models = _refresh_models(srv, account)
    except ValueError as exc:
        models = srv.models.get("data", [])
        warning = str(exc)
    return account, models, warning


# ------------------------------------------------------------- API handlers


def api_account(srv: ConsoleServer, body: Dict[str, Any]) -> Dict[str, Any]:
    token = str(body.get("token") or "").strip()
    label = str(body.get("label") or "").strip()
    name = str(body.get("name") or "").strip()
    if not token:
        raise ValueError("请粘贴登录凭据（token / session）")
    before = {a.name: a.token for a in srv.store.accounts}
    account = srv.store.set_token(token, label, name)
    try:
        models = _refresh_models(srv, account)
    except ValueError as exc:
        if account.name not in before:
            srv.store.remove(account.name)
        else:
            account.token = before[account.name]
            account.auth_failed = False
            account.last_error = str(exc)
            srv.store.save()
        return {"ok": False, "error": str(exc), "accounts": _public_accounts(srv)}
    return {"ok": True, "models": models, "account": account.public(),
            "accounts": _public_accounts(srv)}


def api_account_remove(srv: ConsoleServer, body: Dict[str, Any]) -> Dict[str, Any]:
    name = str(body.get("name") or "").strip()
    if not name:
        raise ValueError("缺少账号名称")
    if not srv.store.remove(name):
        raise ValueError("账号不存在：" + name)
    if not any(a.token for a in srv.store.accounts):
        srv.models = {"ts": 0.0, "data": [], "attempt_at": 0.0}
    return {"ok": True, "accounts": _public_accounts(srv)}


def api_account_clear(srv: ConsoleServer, body: Dict[str, Any]) -> Dict[str, Any]:
    srv.store.clear()
    srv.models = {"ts": 0.0, "data": [], "attempt_at": 0.0}
    return {"ok": True}


def api_accounts_active(srv: ConsoleServer, body: Dict[str, Any]) -> Dict[str, Any]:
    srv.store.set_active(str(body.get("name") or "").strip())
    return {"ok": True, "active": srv.store.active}


def api_strategy(srv: ConsoleServer, body: Dict[str, Any]) -> Dict[str, Any]:
    srv.store.set_strategy(str(body.get("strategy") or "").strip())
    return {"ok": True, "strategy": srv.store.strategy}


def api_login_password(srv: ConsoleServer, body: Dict[str, Any]) -> Dict[str, Any]:
    provider = make_provider(srv.cfg)
    if not provider.capabilities().get("password_login"):
        raise ValueError("该平台不支持在控制台密码登录：请到官网登录后把凭据粘贴到控制台。")
    phone = str(body.get("phone") or "").strip()
    password = str(body.get("password") or "")
    if not PHONE_RE.match(phone):
        raise ValueError("请输入 11 位中国大陆手机号")
    if not password:
        raise ValueError("请输入密码")
    try:
        result = provider.login_password(phone, password)
    except (ProviderError, net.NetworkError) as exc:
        raise ValueError(f"登录失败：{exc}") from exc
    account, models, warning = _save_login(srv, result)
    out = {"ok": True, "mode": "password", "account": account.public(),
           "models": models, "accounts": _public_accounts(srv)}
    if warning:
        out["warning"] = warning
    return out


def api_device_login_start(srv: ConsoleServer, body: Dict[str, Any]) -> Dict[str, Any]:
    """Start an OAuth device-code login (Qwen / Kimi …). Returns the auth URL.

    The console opens the URL for the user; the user authorizes on the
    platform side; then the console calls ``/api/device/login/poll``.
    """
    provider = make_provider(srv.cfg)
    if not provider.capabilities().get("device_login"):
        raise ValueError("该平台不支持设备码登录。")
    try:
        result = provider.start_device_login()
    except (ProviderError, net.NetworkError) as exc:
        raise ValueError(f"发起设备码登录失败：{exc}") from exc
    device_code = str(result.get("device_code") or "")
    code_verifier = str(result.get("code_verifier") or "")
    if not device_code or not code_verifier:
        raise ValueError("上游未返回完整的设备码凭据，请稍后重试")
    with srv.lock:
        srv.pending_device = {"device_code": device_code,
                              "code_verifier": code_verifier,
                              "ts": time.time()}
    return {"ok": True, "auth_url": result.get("auth_url", ""),
            "user_code": result.get("user_code", ""),
            "expires_in": result.get("expires_in", 300)}


def api_device_login_poll(srv: ConsoleServer, body: Dict[str, Any]) -> Dict[str, Any]:
    """Poll the device-code flow until the user approves, then save the account."""
    provider = make_provider(srv.cfg)
    if not provider.capabilities().get("device_login"):
        raise ValueError("该平台不支持设备码登录。")
    with srv.lock:
        pending = srv.pending_device or {}
        device_code = str(pending.get("device_code") or "")
        code_verifier = str(pending.get("code_verifier") or "")
        started = float(pending.get("ts") or 0.0)
    if not device_code or not code_verifier:
        raise ValueError("没有进行中的设备码登录：请先点「设备码登录」获取授权地址")
    if time.time() - started > PENDING_TTL_SECONDS:
        with srv.lock:
            srv.pending_device = {}
        raise ValueError("设备码登录会话已过期，请重新发起")
    try:
        result = provider.poll_device_login(device_code, code_verifier)
    except (ProviderError, net.NetworkError) as exc:
        raise ValueError(f"设备码登录未完成：{exc}") from exc
    finally:
        with srv.lock:
            srv.pending_device = {}
    account, models, warning = _save_login(srv, result)
    out = {"ok": True, "mode": "device", "account": account.public(),
           "models": models, "accounts": _public_accounts(srv)}
    if warning:
        out["warning"] = warning
    return out


def api_sms_send(srv: ConsoleServer, body: Dict[str, Any]) -> Dict[str, Any]:
    provider = make_provider(srv.cfg)
    caps = provider.capabilities()
    purpose = str(body.get("purpose") or "login").strip()
    need = {"login": "sms_login", "register": "register",
            "set_password": "set_password"}.get(purpose)
    if need is None:
        raise ValueError("不支持的验证码用途：" + purpose)
    if not caps.get(need):
        raise ValueError("该平台不支持此操作。")
    phone = str(body.get("phone") or "").strip()
    if not PHONE_RE.match(phone):
        raise ValueError("请输入 11 位中国大陆手机号")
    now = time.time()
    with srv.lock:
        left = srv.sms_sent_at.get(phone, 0.0) + SMS_COOLDOWN_SECONDS - now
        if left > 0:
            raise ValueError(f"验证码发送过于频繁，请 {int(left) + 1} 秒后再试")
        srv.sms_sent_at[phone] = now
    try:
        result = provider.send_sms(purpose, phone)
    except (ProviderError, net.NetworkError) as exc:
        with srv.lock:
            srv.sms_sent_at.pop(phone, None)
        raise ValueError(f"发送验证码失败：{exc}") from exc
    msgid = str(result.get("msgid") or "")
    if not msgid:
        raise ValueError("上游未返回 msgid，请稍后重试")
    with srv.lock:
        srv.pending_sms[f"{purpose}:{phone}"] = {
            "msgid": msgid, "identity": result.get("identity"), "ts": now}
    return {"ok": True, "phone": phone, "purpose": purpose, "cooldown": SMS_COOLDOWN_SECONDS,
            "message": "验证码已下发，请在 5 分钟内填写"}


def api_sms_submit(srv: ConsoleServer, body: Dict[str, Any]) -> Dict[str, Any]:
    provider = make_provider(srv.cfg)
    purpose = str(body.get("purpose") or "login").strip()
    phone = str(body.get("phone") or "").strip()
    code = str(body.get("code") or "").strip()
    password = str(body.get("password") or "")
    if not PHONE_RE.match(phone):
        raise ValueError("请输入 11 位中国大陆手机号")
    if not re.match(r"^\d{4,8}$", code):
        raise ValueError("请输入短信里的数字验证码")
    key = f"{purpose}:{phone}"
    with srv.lock:
        pending = dict(srv.pending_sms.get(key) or {})
    if not pending or time.time() - float(pending.get("ts") or 0) > PENDING_TTL_SECONDS:
        raise ValueError("验证码会话已过期，请重新点「发送验证码」")
    try:
        result = provider.submit_sms(purpose, phone, code, pending["msgid"],
                                     password=password, identity=pending.get("identity"))
    except (ProviderError, net.NetworkError) as exc:
        raise ValueError(f"验证失败：{exc}") from exc
    with srv.lock:
        srv.pending_sms.pop(key, None)
    account, models, warning = _save_login(srv, result)

    out: Dict[str, Any] = {"ok": True, "mode": purpose, "account": account.public(),
                           "models": models, "accounts": _public_accounts(srv)}
    if warning:
        out["warning"] = warning
    if purpose == "register":
        bonus = 0
        extra: Dict[str, Any] = {}
        try:
            extra = provider.post_register(account) or {}
            bonus = int(extra.get("claimed_points") or 0)
        except Exception:                                   # noqa: BLE001
            extra = {}
        try:
            run_checkin(provider, account, srv.cfg, force=True)
        except Exception:                                   # noqa: BLE001
            pass
        _refresh_quota(srv, provider, account)
        srv.store.save()
        out["bonus_points"] = bonus
        out["register_bonus"] = extra
        out["account"] = account.public()
        note = "注册并登录成功"
        if bonus:
            note += f"，已领取新手任务 +{bonus} 积分"
        out["message"] = note
    elif purpose == "set_password":
        out["message"] = "密码已设置并登录成功"
    else:
        out["message"] = "短信登录成功"
    return out


def api_checkin(srv: ConsoleServer, body: Dict[str, Any]) -> Dict[str, Any]:
    provider = make_provider(srv.cfg)
    if not provider.capabilities().get("checkin"):
        raise ValueError("该平台不支持每日签到。")
    name = str(body.get("name") or "").strip()
    if name:
        acc = srv.store.find(name)
        if acc is None:
            raise ValueError("账号不存在：" + name)
        targets = [acc]
    else:
        targets = [a for a in srv.store.accounts if a.token and not a.auth_failed and not a.expired]
    if not targets:
        raise ValueError("没有可签到的账号")
    results: List[Dict[str, Any]] = []
    for acc in targets:
        res = run_checkin(provider, acc, srv.cfg, force=True)
        quota = res.get("quota")
        if isinstance(quota, dict) and any(v is not None for v in quota.values()):
            acc.quota = quota
            acc.quota_updated_at = int(time.time())
        else:
            _refresh_quota(srv, provider, acc)
        results.append({"name": acc.name, **{k: v for k, v in res.items() if k != "quota"}})
    srv.store.save()
    return {"ok": True, "results": results, "accounts": _public_accounts(srv)}


def api_checkin_toggle(srv: ConsoleServer, body: Dict[str, Any]) -> Dict[str, Any]:
    enabled = bool(body.get("enabled"))
    update_config({"auto_checkin": enabled})
    srv.cfg["auto_checkin"] = enabled
    out: Dict[str, Any] = {"ok": True, "auto_checkin": enabled}
    if enabled:
        try:
            provider = make_provider(srv.cfg)
            if provider.capabilities().get("checkin"):
                for acc in srv.store.accounts:
                    if acc.token and not acc.auth_failed and not acc.expired:
                        res = run_checkin(provider, acc, srv.cfg, force=False)
                        quota = res.get("quota")
                        if isinstance(quota, dict) and any(v is not None for v in quota.values()):
                            acc.quota = quota
                            acc.quota_updated_at = int(time.time())
                srv.store.save()
                out["note"] = "已开启自动签到，并立即检查了一次；网关守护线程每小时复查一次。"
        except Exception as exc:                            # noqa: BLE001
            out["note"] = f"已开启自动签到（立即检查失败：{exc}；网关守护线程会每小时复查）。"
    else:
        out["note"] = "已关闭自动签到。"
    return out


def api_models_refresh(srv: ConsoleServer, body: Dict[str, Any]) -> Dict[str, Any]:
    models = _refresh_models(srv)
    return {"ok": True, "models": models}


def api_agents_apply(srv: ConsoleServer, body: Dict[str, Any]) -> Dict[str, Any]:
    agent_id = str(body.get("agent") or "").strip()
    models = [str(m) for m in (body.get("models") or []) if str(m).strip()]
    if not models:
        raise ValueError("请至少勾选一个模型")
    agent = get_agent(agent_id)
    if agent is None:
        raise ValueError("未知的智能体：" + agent_id)
    api_key = (str(body.get("api_key") or "").strip()
               or str(srv.cfg.get("gateway_api_key") or "").strip() or "local")
    result = agent.apply(
        models=models,
        base_url=gateway_url(srv.cfg),
        api_key=api_key,
        platform_label=str(srv.cfg.get("platform_label") or srv.cfg.get("platform") or ""),
    )
    result["ok"] = True
    result["agent"] = agent_id
    return result


def api_agents_remove(srv: ConsoleServer, body: Dict[str, Any]) -> Dict[str, Any]:
    agent_id = str(body.get("agent") or "").strip()
    agent = get_agent(agent_id)
    if agent is None:
        raise ValueError("未知的智能体：" + agent_id)
    result = agent.remove(base_url=gateway_url(srv.cfg))
    result["ok"] = True
    return result


def api_verify(srv: ConsoleServer, body: Dict[str, Any]) -> Dict[str, Any]:
    model = str(body.get("model") or "").strip()
    if not model:
        raise ValueError("请选择要验证的模型")
    if not any(a.token for a in srv.store.accounts):
        return {"ok": False, "error": "尚未登录：请先在 ① 登录或粘贴上游凭据"}
    gw = gateway_url(srv.cfg)
    key = str(srv.cfg.get("gateway_api_key") or "").strip()
    headers = {"Authorization": "Bearer " + key} if key else {}
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": "请只回复四个字：桥接正常"}],
        "stream": False,
    }
    started = time.time()
    try:
        code, _h, obj = net.request_json("POST", gw + "/v1/chat/completions",
                                         headers=headers, body=payload, timeout=90)
    except net.NetworkError as exc:
        return {"ok": False, "error": f"请求本地网关失败（网关是否在运行？）：{exc}"}
    latency_ms = int((time.time() - started) * 1000)
    if code != 200:
        message = ""
        if isinstance(obj, dict):
            err = obj.get("error")
            message = str(err.get("message") if isinstance(err, dict) else (err or ""))
        return {"ok": False, "error": f"网关返回 HTTP {code}：{message}", "latency_ms": latency_ms}
    returned = str(obj.get("model") or "") if isinstance(obj, dict) else ""
    content = ""
    try:
        content = obj["choices"][0]["message"].get("content") or ""
    except Exception:                                       # noqa: BLE001
        pass
    return {
        "ok": True,
        "requested_model": model,
        "returned_model": returned,
        "model_match": returned == model,
        "latency_ms": latency_ms,
        "usage": (obj.get("usage") if isinstance(obj, dict) else None) or {},
        "content": str(content)[:200],
    }


def api_service(srv: ConsoleServer, body: Dict[str, Any]) -> Dict[str, Any]:
    svc = _service()
    if svc is None:
        return {"ok": False, "error": "找不到 service.py，无法控制后台服务"}
    action = str(body.get("action") or "").strip().lower()
    target = str(body.get("target") or "gateway").strip().lower()
    actions = {
        ("gateway", "start"): svc.start_gateway,
        ("gateway", "stop"): svc.stop_gateway,
        ("gateway", "restart"): svc.restart_gateway,
    }
    fn = actions.get((target, action))
    if fn is None:
        raise ValueError(f"不支持的操作：{target}/{action}")
    result = fn()
    return {"ok": True, "action": action, "result": result, "service": svc.status()}


def api_service_stop_all(srv: ConsoleServer, body: Dict[str, Any]) -> Dict[str, Any]:
    svc = _service()
    if svc is None:
        return {"ok": False, "error": "找不到 service.py，无法停止服务"}
    threading.Timer(0.6, svc.stop_all).start()
    return {"ok": True, "stopping": True}


_ROUTES = {
    "/api/account": api_account,
    "/api/account/remove": api_account_remove,
    "/api/account/clear": api_account_clear,
    "/api/accounts/active": api_accounts_active,
    "/api/strategy": api_strategy,
    "/api/login/password": api_login_password,
    "/api/device/login/start": api_device_login_start,
    "/api/device/login/poll": api_device_login_poll,
    "/api/sms/send": api_sms_send,
    "/api/sms/submit": api_sms_submit,
    "/api/checkin": api_checkin,
    "/api/checkin/toggle": api_checkin_toggle,
    "/api/models/refresh": api_models_refresh,
    "/api/agents/apply": api_agents_apply,
    "/api/agents/remove": api_agents_remove,
    "/api/verify": api_verify,
    "/api/service": api_service,
    "/api/service/stop-all": api_service_stop_all,
}


class ConsoleHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "model-bridge-console/" + __version__

    @property
    def srv(self) -> ConsoleServer:
        return self.server  # type: ignore[return-value]

    def log_message(self, fmt: str, *args: Any) -> None:
        return

    def _send(self, status: int, raw: bytes, ctype: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(raw)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _json(self, status: int, payload: Any) -> None:
        self._send(status, json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                   "application/json; charset=utf-8")

    def do_GET(self) -> None:                           # noqa: N802
        path = self.path.split("?")[0]
        if path in ("/", "/index.html"):
            return self._send(200, PAGE.encode("utf-8"), "text/html; charset=utf-8")
        if path == "/api/status":
            try:
                return self._json(200, status_payload(self.srv))
            except Exception as exc:                    # noqa: BLE001
                return self._json(500, {"ok": False, "error": str(exc)})
        return self._json(404, {"ok": False, "error": "not found"})

    def do_POST(self) -> None:                          # noqa: N802
        path = self.path.split("?")[0]
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        try:
            body = json.loads(raw.decode("utf-8") or "{}")
        except Exception:                               # noqa: BLE001
            body = {}
        if not isinstance(body, dict):
            body = {}
        fn = _ROUTES.get(path)
        if fn is None:
            return self._json(404, {"ok": False, "error": "not found"})
        try:
            self.srv.store.refresh_if_changed()
            return self._json(200, fn(self.srv, body))
        except (ValueError, AgentError, ProviderError) as exc:
            return self._json(200, {"ok": False, "error": str(exc)})
        except Exception as exc:                        # noqa: BLE001
            return self._json(200, {"ok": False, "error": f"内部错误：{exc}"})


# ------------------------------------------------------------------- page

PAGE = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>model-bridge 控制台</title>
<style>
:root { --bg:#f5f7fb; --card:#fff; --ink:#1b2233; --muted:#6b7488; --line:#e3e8f0;
        --accent:#2f5fe3; --ok:#1a7f4b; --bad:#b12c3a; --warn:#b96a00; }
* { box-sizing:border-box; }
body { margin:0; background:var(--bg); color:var(--ink);
       font:14px/1.6 -apple-system,BlinkMacSystemFont,"PingFang SC","Microsoft YaHei",sans-serif; }
.wrap { max-width:960px; margin:0 auto; padding:22px 18px 40px; }
header { display:flex; align-items:flex-start; justify-content:space-between; gap:14px; flex-wrap:wrap; }
h1 { margin:0; font-size:21px; letter-spacing:.2px; }
.sub { color:var(--muted); font-size:12.5px; margin-top:2px; }
.svc-bar { display:flex; align-items:center; gap:8px; flex-wrap:wrap; }
.pill { display:inline-flex; align-items:center; gap:6px; background:var(--card); border:1px solid var(--line);
        border-radius:999px; padding:4px 11px; font-size:12.5px; }
.dot { width:8px; height:8px; border-radius:50%; background:#9aa3b5; display:inline-block; }
.dot.ok { background:var(--ok); } .dot.bad { background:var(--bad); }
.btn { background:var(--accent); color:#fff; border:1px solid var(--accent); border-radius:8px;
       padding:7px 13px; font-size:13px; cursor:pointer; font-weight:600; }
.btn:hover { opacity:.92; }
.btn.ghost { background:#fff; color:var(--ink); border-color:var(--line); font-weight:500; }
.btn.danger { color:var(--bad); border-color:#f0ccd1; }
.btn.sm { padding:3px 8px; font-size:12px; border-radius:6px; }
.btn:disabled { opacity:.5; cursor:not-allowed; }
.card { background:var(--card); border:1px solid var(--line); border-radius:12px; padding:16px 18px; margin-top:14px; }
.card h2 { margin:0 0 6px; font-size:15px; }
.card h2 .count { color:var(--muted); font-weight:400; font-size:12.5px; }
.hint { color:var(--muted); font-size:12.5px; margin:0 0 10px; }
.row { display:flex; align-items:center; gap:8px; flex-wrap:wrap; margin-top:8px; }
input[type=text], input[type=password], select { border:1px solid var(--line); border-radius:8px;
       padding:7px 10px; font-size:13px; background:#fff; color:var(--ink); min-width:160px; }
input[type=password] { min-width:200px; }
.row input.flex { flex:1; min-width:220px; }
.chips { display:flex; flex-wrap:wrap; gap:7px; margin-top:6px; }
.chip { display:inline-flex; align-items:center; gap:5px; border:1px solid var(--line); border-radius:999px;
        padding:3px 10px; font-size:12.5px; background:#fbfcfe; cursor:pointer; }
.chip input { accent-color:var(--accent); margin:0; }
.muted { color:var(--muted); font-size:12.5px; }
.msg { font-size:12.5px; margin-top:8px; color:var(--muted); white-space:pre-wrap; }
.msg.ok { color:var(--ok); } .msg.bad { color:var(--bad); }
.out { background:#f7f9fc; border:1px solid var(--line); border-radius:8px; padding:10px 12px;
       font:12.5px/1.6 ui-monospace,Menlo,Consolas,monospace; margin:10px 0 0; white-space:pre-wrap; min-height:20px; }
table.pool { width:100%; border-collapse:collapse; margin-top:10px; font-size:12.5px; }
table.pool th { text-align:left; color:var(--muted); font-weight:500; padding:6px 6px; border-bottom:1px solid var(--line); white-space:nowrap; }
table.pool td { padding:7px 6px; border-bottom:1px solid #eef2f7; vertical-align:top; }
table.pool td.ops { white-space:nowrap; }
table.pool td.ops .btn { margin-right:4px; }
.tag { display:inline-block; border-radius:999px; padding:1px 8px; font-size:11.5px; border:1px solid transparent; }
.tag.ok { background:#e8f5ee; color:var(--ok); }
.tag.bad { background:#fbecee; color:var(--bad); }
.tag.warn { background:#fdf3e3; color:var(--warn); }
.tag.pin { background:#e9eefc; color:var(--accent); }
.toast { position:fixed; left:50%; top:14px; transform:translateX(-50%) translateY(-70px); opacity:0;
         transition:all .25s; background:#1b2233; color:#fff; padding:7px 14px; border-radius:8px; font-size:13px; z-index:9; }
.toast.show { transform:translateX(-50%) translateY(0); opacity:1; }
.toast.ok { background:var(--ok); } .toast.bad { background:var(--bad); }
.disclaimer { text-align:center; margin-top:20px; font-size:11.5px; color:#8a93a8; }
.stopped { max-width:520px; margin:16vh auto; text-align:center; }
.stopped h2 { margin:0 0 8px; }
code { background:#eef2f8; padding:1px 5px; border-radius:4px; font-size:12px; }
.sep { border-top:1px dashed var(--line); margin:12px 0 4px; }
</style>
</head>
<body>
<div class="wrap">
  <header>
    <div>
      <h1 id="title">model-bridge</h1>
      <div class="sub">本地桥接控制台 · 凭据与配置只保存在本机</div>
    </div>
    <div class="svc-bar">
      <span class="pill"><span class="dot" id="svc-dot"></span><span id="svc-text">网关检测中…</span></span>
      <button class="btn ghost" id="btn-gw-toggle" onclick="svcAction('toggle')">启动网关</button>
      <button class="btn ghost" onclick="svcAction('restart')">重启</button>
      <button class="btn ghost danger" onclick="stopAll()">停止全部</button>
    </div>
  </header>
  <div id="toast" class="toast"></div>

  <section class="card">
    <h2>① 登录上游账号 <span class="count" id="acct-count"></span></h2>
    <p class="hint">登录凭据只写入本机 <code>accounts.json</code>（权限 600），不会上传，也不会出现在日志里。
      有多个账号时会组成账号池：网关按策略轮换，单个账号失效/额度不足会自动跳过。</p>
    <div id="login-box"></div>
    <div class="sep"></div>
    <div class="row">
      <input id="token" type="password" class="flex" placeholder="或直接粘贴登录凭据（token / session）" autocomplete="off">
      <input id="label" type="text" placeholder="备注（可选）" style="max-width:150px">
      <button class="btn" onclick="saveAccount()">保存并校验</button>
    </div>
    <div class="msg" id="acct-msg"></div>
    <div id="pool-box"></div>
    <div class="row" id="pool-ctl">
      <label class="muted">轮换策略
        <select id="strategy" onchange="setStrategy()">
          <option value="balance">按余额最多优先</option>
          <option value="round_robin">轮询</option>
          <option value="lru">最久未用优先</option>
        </select>
      </label>
      <label class="muted" id="auto-ck-wrap"><input type="checkbox" id="auto-ck" onchange="toggleAutoCheckin()"> 自动每日签到</label>
      <button class="btn ghost" id="btn-ck-all" onclick="checkinAll()">立即签到</button>
    </div>
  </section>

  <section class="card">
    <h2>② 选择模型 <span class="count" id="models-count"></span></h2>
    <div class="chips" id="models-box"><span class="muted">还没有模型：先完成第 ① 步</span></div>
    <div class="row"><button class="btn ghost" onclick="refreshModels()">刷新模型列表</button></div>
  </section>

  <section class="card">
    <h2>③ 写入智能体（一键配置）</h2>
    <p class="hint">选一个你正在用的智能体，把它需要的 provider 配置直接写好：会先备份原文件、只增改指向本桥的条目，
      其它服务商保持原样。dsh 写入后下一个请求即生效。</p>
    <div class="row">
      <select id="agent-sel" onchange="onAgentChange()"></select>
      <input id="api-key" type="text" class="flex" placeholder="网关访问 Key（留空 = 本机免 Key）">
      <button class="btn" onclick="applyAgent()">写入所选模型</button>
      <button class="btn ghost" onclick="removeAgent()">从该智能体移除</button>
    </div>
    <div class="msg" id="agent-hint"></div>
    <div class="msg" id="agent-msg"></div>
  </section>

  <section class="card">
    <h2>④ 验证</h2>
    <p class="hint">通过本地网关发一条测试消息，核对返回的 <code>model</code> 字段与请求一致，防上游静默回落。</p>
    <div class="row">
      <select id="verify-model"></select>
      <button class="btn" onclick="verify()">发送测试消息</button>
    </div>
    <pre class="out" id="verify-out"></pre>
  </section>

  <div class="disclaimer">上游额度归你的账号所有，请合理使用；凭据只保存在本机。</div>
</div>
<script>
const $ = id => document.getElementById(id);
let ST = null;
let LOGIN_SIG = '';
let SMS_TIMER = null;
let devicePollTimer = null;
function esc(s) {
  return String(s == null ? '' : s).replace(/[&<>"']/g, c => (
    {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}
function toast(text, ok) {
  const t = $('toast'); t.textContent = text; t.className = 'toast show ' + (ok ? 'ok' : 'bad');
  setTimeout(() => { t.className = 'toast'; }, 2800);
}
async function api(path, body) {
  const opts = body === undefined ? {} : {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)};
  try {
    const res = await fetch(path, opts);
    return await res.json();
  } catch (e) { return {ok: false, error: '请求失败：' + e.message}; }
}
async function load() {
  const d = await api('/api/status');
  if (!d.ok) { toast('加载状态失败：' + (d.error || ''), false); return; }
  ST = d; render();
}
function renderLoginBox(caps) {
  const sig = JSON.stringify(caps);
  if (sig === LOGIN_SIG) return;
  LOGIN_SIG = sig;
  let html = '';
  if (caps.device_login) {
    html += '<div class="row"><button class="btn" onclick="deviceLogin()">设备码登录</button>'
      + '<button class="btn ghost" onclick="deviceLoginPollOnce()">完成设备码登录</button></div>';
  }
  if (caps.password_login) {
    html += '<div class="row"><input id="lg-phone" type="text" placeholder="手机号" maxlength="11">'
      + '<input id="lg-pwd" type="password" placeholder="密码">'
      + '<button class="btn" onclick="loginPassword()">密码登录</button></div>';
  }
  const purposes = [];
  if (caps.sms_login) purposes.push(['login', '短信登录']);
  if (caps.register) purposes.push(['register', '注册新账号']);
  if (caps.set_password) purposes.push(['set_password', '给已有账号设置密码']);
  if (purposes.length) {
    html += '<div class="row"><input id="sms-phone" type="text" placeholder="手机号" maxlength="11">'
      + '<select id="sms-purpose" onchange="onPurposeChange()">'
      + purposes.map(p => '<option value="' + p[0] + '">' + esc(p[1]) + '</option>').join('')
      + '</select>'
      + '<button class="btn ghost" id="btn-sms-send" onclick="smsSend()">发送验证码</button></div>'
      + '<div class="row"><input id="sms-code" type="text" placeholder="短信验证码" maxlength="8">'
      + '<input id="sms-pwd" type="password" placeholder="密码（6~32 位）">'
      + '<button class="btn" onclick="smsSubmit()">提交</button></div>';
  }
  $('login-box').innerHTML = html;
  onPurposeChange();
}
function onPurposeChange() {
  const sel = $('sms-purpose'); const pwd = $('sms-pwd');
  if (!sel || !pwd) return;
  const p = sel.value;
  pwd.style.display = (p === 'login') ? 'none' : '';
  pwd.placeholder = (p === 'register') ? '设置登录密码（6~32 位）' : '新密码（6~32 位）';
}
function ckTag(a) {
  const ck = a.daily_checkin || {};
  const err = ck.error || '';
  if (ck.status === 'claimed') return '<span class="tag ok">已签到' + (ck.amount ? ' +' + ck.amount : '') + '</span>';
  if (err) return '<span class="tag bad">暂不可领' + (ck.amount ? ' +' + ck.amount : '') + '</span>'
    + '<div class="muted">' + esc(err) + '</div>';
  if (ck.status === 'available') return '<span class="tag warn">可签到' + (ck.amount ? ' +' + ck.amount : '') + '</span>';
  return '<span class="muted">—</span>';
}
function renderPool(st) {
  const accs = st.accounts || [];
  const caps = st.capabilities || {};
  $('acct-count').textContent = accs.length ? '（' + accs.length + ' 个）' : '';
  if (!accs.length) {
    $('pool-box').innerHTML = '<div class="muted" style="margin-top:8px">还没有账号：在上面登录，或粘贴凭据。</div>';
  } else {
    const rows = accs.map(a => {
      const tags = [];
      if (!a.logged_in) tags.push('<span class="tag bad">未登录</span>');
      else if (a.expired) tags.push('<span class="tag bad">已过期</span>');
      else if (a.auth_failed) tags.push('<span class="tag bad">登录态失效</span>');
      else tags.push('<span class="tag ok">正常</span>');
      if (a.cooling_seconds > 0) tags.push('<span class="tag warn">冷却 ' + Math.ceil(a.cooling_seconds) + 's</span>');
      if (st.active === a.name) tags.push('<span class="tag pin">已钉选</span>');
      const q = a.quota || {};
      const qtext = (q.available != null)
        ? ('可用 ' + q.available + (q.daily_balance != null ? '<div class="muted">日 ' + q.daily_balance + '</div>' : ''))
        : '<span class="muted">—</span>';
      const days = a.expires_in_days != null ? (a.expires_in_days + ' 天') : '—';
      const nameArg = "decodeURIComponent('" + encodeURIComponent(a.name) + "')";
      const ops = [];
      if (st.active === a.name) ops.push('<button class="btn ghost sm" onclick="pinAccount(\'\')">取消钉选</button>');
      else ops.push('<button class="btn ghost sm" onclick="pinAccount(' + nameArg + ')">钉选</button>');
      if (caps.checkin) ops.push('<button class="btn ghost sm" onclick="doCheckin(' + nameArg + ')">签到</button>');
      ops.push('<button class="btn ghost sm danger" onclick="removeAccount(' + nameArg + ')">删除</button>');
      return '<tr><td>' + esc(a.label || a.name) + '<div class="muted">' + esc(a.name) + '</div></td>'
        + '<td>' + tags.join(' ') + '</td><td>' + qtext + '</td><td>' + days + '</td>'
        + '<td>' + ckTag(a) + (a.last_error ? '<div class="muted">' + esc(a.last_error) + '</div>' : '') + '</td>'
        + '<td class="ops">' + ops.join('') + '</td></tr>';
    }).join('');
    $('pool-box').innerHTML = '<table class="pool"><thead><tr>'
      + '<th>账号</th><th>状态</th><th>额度</th><th>凭据剩余</th><th>签到</th><th>操作</th>'
      + '</tr></thead><tbody>' + rows + '</tbody></table>';
  }
  $('strategy').value = st.strategy || 'balance';
  $('auto-ck').checked = !!st.auto_checkin;
  $('auto-ck-wrap').style.display = caps.checkin ? '' : 'none';
  $('btn-ck-all').style.display = caps.checkin ? '' : 'none';
}
function render() {
  const st = ST || {};
  $('title').textContent = 'model-bridge · ' + (st.platform_label || '');
  const gwOk = !!st.gateway_ok;
  $('svc-dot').className = 'dot ' + (gwOk ? 'ok' : 'bad');
  $('svc-text').textContent = gwOk ? '网关运行中' : '网关未启动';
  $('btn-gw-toggle').textContent = gwOk ? '停止网关' : '启动网关';

  renderLoginBox(st.capabilities || {});
  renderPool(st);

  const models = st.models || [];
  $('models-count').textContent = models.length ? '（' + models.length + ' 个）' : '';
  if (!models.length) {
    $('models-box').innerHTML = '<span class="muted">还没有模型：先完成第 ① 步，再点「刷新模型列表」</span>';
  } else {
    $('models-box').innerHTML = models.map(m =>
      '<label class="chip"><input type="checkbox" class="mdl" value="' + esc(m.id) + '" checked> ' + esc(m.id) + '</label>').join('');
  }
  const sel = $('verify-model');
  const prev = sel.value;
  sel.innerHTML = models.map(m => '<option value="' + esc(m.id) + '">' + esc(m.id) + '</option>').join('');
  if (prev && models.some(m => m.id === prev)) sel.value = prev;

  const agents = st.agents || [];
  const asel = $('agent-sel');
  const aprev = asel.value;
  asel.innerHTML = agents.map(ag =>
    '<option value="' + esc(ag.id) + '">'
    + esc(ag.label)
    + (ag.installed && ag.installed.length ? ' ✓ 已写入' : '') + '</option>').join('');
  if (aprev && agents.some(ag => ag.id === aprev)) asel.value = aprev;
  onAgentChange();
}
function onAgentChange() {
  const agents = (ST && ST.agents) || [];
  const ag = agents.find(x => x.id === $('agent-sel').value);
  $('agent-hint').textContent = !ag ? '' : (ag.kind === 'manual'
    ? '该智能体需要在软件界面里手动填写：点「写入所选模型」会给出要粘贴的内容和步骤。'
    : '将写入本机配置文件并先备份原文件：' + ag.label);
}
function selectedModels() {
  return [...document.querySelectorAll('.mdl:checked')].map(i => i.value);
}
function showAcctMsg(text, ok) {
  const box = $('acct-msg');
  box.textContent = text; box.className = 'msg ' + (ok ? 'ok' : 'bad');
}
async function saveAccount() {
  const token = $('token').value.trim();
  if (!token) return showAcctMsg('请先粘贴登录凭据', false);
  showAcctMsg('正在校验凭据…', true);
  const d = await api('/api/account', {token: token, label: $('label').value.trim()});
  if (d.ok) {
    showAcctMsg('✓ 凭据有效，拿到 ' + (d.models || []).length + ' 个模型', true);
    $('token').value = ''; $('label').value = '';
  } else {
    showAcctMsg('✗ ' + d.error, false);
  }
  load();
}
async function loginPassword() {
  const phone = $('lg-phone').value.trim();
  const password = $('lg-pwd').value;
  if (!phone || !password) return showAcctMsg('请填写手机号和密码', false);
  showAcctMsg('正在登录…', true);
  const d = await api('/api/login/password', {phone: phone, password: password});
  if (d.ok) {
    showAcctMsg('✓ 登录成功，拿到 ' + (d.models || []).length + ' 个模型' + (d.warning ? '（' + d.warning + '）' : ''), true);
    $('lg-pwd').value = '';
  } else showAcctMsg('✗ ' + d.error, false);
  load();
}
async function deviceLogin() {
  showAcctMsg('正在申请设备码…', true);
  const d = await api('/api/device/login/start', {});
  if (!d.ok) return showAcctMsg('✗ ' + d.error, false);
  window.open(d.auth_url, '_blank');
  showAcctMsg('已在浏览器打开授权页：完成授权后点「完成设备码登录」。'
    + (d.user_code ? '（验证码 ' + d.user_code + '）' : ''), true);
  devicePollTimer = setInterval(devicePoll, 4000);
}
async function deviceLoginPollOnce() {
  const d = await api('/api/device/login/poll', {});
  if (d.ok) {
    clearInterval(devicePollTimer);
    showAcctMsg('✓ 设备码登录成功，拿到 ' + (d.models || []).length + ' 个模型' + (d.warning ? '（' + d.warning + '）' : ''), true);
    load();
  } else if (d.error) showAcctMsg('✗ ' + d.error, false);
}
async function devicePoll() {
  const d = await api('/api/device/login/poll', {});
  if (d.ok) {
    clearInterval(devicePollTimer);
    showAcctMsg('✓ 设备码登录成功，拿到 ' + (d.models || []).length + ' 个模型' + (d.warning ? '（' + d.warning + '）' : ''), true);
    load();
  }
}
function smsCooldown(seconds) {
  const btn = $('btn-sms-send');
  if (!btn) return;
  let left = Math.ceil(seconds || 0);
  if (SMS_TIMER) clearInterval(SMS_TIMER);
  if (left <= 0) { btn.disabled = false; btn.textContent = '发送验证码'; return; }
  btn.disabled = true; btn.textContent = '重新发送（' + left + 's）';
  SMS_TIMER = setInterval(() => {
    left -= 1;
    if (left <= 0) { clearInterval(SMS_TIMER); btn.disabled = false; btn.textContent = '发送验证码'; }
    else btn.textContent = '重新发送（' + left + 's）';
  }, 1000);
}
async function smsSend() {
  const phone = $('sms-phone').value.trim();
  const purpose = $('sms-purpose').value;
  if (!/^1\d{10}$/.test(phone)) return showAcctMsg('请输入 11 位中国大陆手机号', false);
  showAcctMsg('正在发送验证码…', true);
  const d = await api('/api/sms/send', {phone: phone, purpose: purpose});
  if (d.ok) { showAcctMsg('✓ ' + d.message, true); smsCooldown(d.cooldown || 60); }
  else showAcctMsg('✗ ' + d.error, false);
}
async function smsSubmit() {
  const phone = $('sms-phone').value.trim();
  const purpose = $('sms-purpose').value;
  const code = $('sms-code').value.trim();
  const password = purpose === 'login' ? '' : $('sms-pwd').value;
  if (!code) return showAcctMsg('请输入短信验证码', false);
  if (purpose !== 'login' && password.length < 6) return showAcctMsg('密码长度需为 6~32 位', false);
  showAcctMsg(purpose === 'register' ? '正在注册…' : '正在提交…', true);
  const d = await api('/api/sms/submit', {phone: phone, purpose: purpose, code: code, password: password});
  if (d.ok) {
    showAcctMsg('✓ ' + (d.message || '成功') + '，拿到 ' + (d.models || []).length + ' 个模型'
      + (d.warning ? '（' + d.warning + '）' : ''), true);
    $('sms-code').value = ''; $('sms-pwd').value = '';
  } else showAcctMsg('✗ ' + d.error, false);
  load();
}
async function pinAccount(name) {
  const d = await api('/api/accounts/active', {name: name});
  if (!d.ok) toast('✗ ' + d.error, false);
  load();
}
async function removeAccount(name) {
  if (!confirm('删除账号「' + name + '」的本机凭据？（不影响平台上的账号）')) return;
  const d = await api('/api/account/remove', {name: name});
  if (!d.ok) toast('✗ ' + d.error, false); else toast('已删除本机凭据', true);
  load();
}
async function setStrategy() {
  const d = await api('/api/strategy', {strategy: $('strategy').value});
  toast(d.ok ? '✓ 策略已更新' : ('✗ ' + d.error), !!d.ok);
  load();
}
async function toggleAutoCheckin() {
  const d = await api('/api/checkin/toggle', {enabled: $('auto-ck').checked});
  toast(d.ok ? ('✓ ' + (d.note || '已更新')) : ('✗ ' + d.error), !!d.ok);
  load();
}
async function doCheckin(name) {
  const d = await api('/api/checkin', {name: name});
  if (!d.ok) return toast('✗ ' + d.error, false);
  const r = (d.results || [])[0] || {};
  if (r.claimed) toast('✓ 已签到 +' + (r.amount || 0), true);
  else if (r.error) toast('✗ ' + r.error, false);
  else toast('今日已签到或暂不可领', true);
  load();
}
async function checkinAll() {
  const d = await api('/api/checkin', {});
  if (!d.ok) return toast('✗ ' + d.error, false);
  const list = d.results || [];
  const ok = list.filter(r => r.claimed).length;
  const bad = list.filter(r => r.error).length;
  toast('✓ 签到完成：成功 ' + ok + ' 个' + (bad ? '，失败 ' + bad + ' 个' : ''), true);
  load();
}
async function refreshModels() {
  const d = await api('/api/models/refresh', {});
  toast(d.ok ? '✓ 已刷新模型列表' : ('✗ ' + d.error), !!d.ok);
  load();
}
async function applyAgent() {
  const agent = $('agent-sel').value;
  const models = selectedModels();
  const box = $('agent-msg');
  if (!agent) return toast('请选择智能体', false);
  if (!models.length) return toast('请先在上方勾选至少一个模型', false);
  const d = await api('/api/agents/apply', {agent: agent, models: models, api_key: $('api-key').value.trim()});
  if (!d.ok) { box.className = 'msg bad'; box.textContent = '✗ ' + d.error; return; }
  if (d.manual) {
    box.className = 'msg';
    const fields = Object.entries(d.fields || {}).map(([k, v]) => '<b>' + esc(k) + '</b>：<code>' + esc(v) + '</code>').join(' ｜ ');
    const steps = (d.steps || []).map((s, i) => (i + 1) + '. ' + esc(s)).join('<br>');
    box.innerHTML = fields + '<br>' + steps;
  } else {
    box.className = 'msg ok';
    box.textContent = '✓ 已写入 ' + d.count + ' 个模型 → ' + d.path
      + (d.backup ? '（原文件已备份到 ' + d.backup + '）' : '（新建文件）')
      + (d.note ? ' ' + d.note : '');
  }
  load();
}
async function removeAgent() {
  const agent = $('agent-sel').value;
  if (!agent) return;
  const d = await api('/api/agents/remove', {agent: agent});
  const box = $('agent-msg');
  if (!d.ok) { box.className = 'msg bad'; box.textContent = '✗ ' + d.error; }
  else if (d.manual) { box.className = 'msg'; box.textContent = '该智能体为手动配置，请按软件界面自行移除。'; }
  else {
    box.className = 'msg ok';
    box.textContent = '✓ 已移除 ' + (d.removed || 0) + ' 项' + (d.backup ? '（备份：' + d.backup + '）' : '');
  }
  load();
}
async function verify() {
  const model = $('verify-model').value;
  if (!model) return toast('没有可验证的模型', false);
  $('verify-out').textContent = '发送中…';
  const d = await api('/api/verify', {model: model});
  if (!d.ok) { $('verify-out').textContent = '✗ ' + d.error + (d.latency_ms ? '（' + d.latency_ms + ' ms）' : ''); return; }
  const lines = [
    '请求模型：' + d.requested_model,
    '返回模型：' + (d.returned_model || '（空）'),
    '一致性：' + (d.model_match ? '✓ 一致' : '⚠ 不一致，疑似上游静默回落，请换模型或换 A 端'),
    '延迟：' + d.latency_ms + ' ms',
  ];
  if (d.usage && Object.keys(d.usage).length) lines.push('用量：' + JSON.stringify(d.usage));
  lines.push('回复：' + (d.content || '（空）'));
  $('verify-out').textContent = lines.join('\n');
}
async function svcAction(action) {
  const gwOk = ST && ST.gateway_ok;
  const real = action === 'toggle' ? (gwOk ? 'stop' : 'start') : action;
  $('svc-text').textContent = '处理中…';
  const d = await api('/api/service', {action: real, target: 'gateway'});
  toast(d.ok ? ('✓ 网关已' + (real === 'start' ? '启动' : real === 'stop' ? '停止' : '重启')) : ('✗ ' + d.error), !!d.ok);
  setTimeout(load, 900);
}
async function stopAll() {
  if (!confirm('停止全部服务后需要重新运行 python3 service.py start 才能恢复，继续？')) return;
  await api('/api/service/stop-all', {});
  document.body.innerHTML = '<div class="stopped"><h2>服务已全部停止</h2>'
    + '<div>重新启动：在项目目录运行 <code>python3 service.py start</code></div></div>';
}
setInterval(() => { if (!document.hidden) load(); }, 15000);
load();
</script>
</body>
</html>
"""


def make_server(cfg: Dict[str, Any], store: Any, port: Optional[int] = None) -> ConsoleServer:
    host = str(cfg.get("host") or "127.0.0.1")
    bind_port = int(port if port is not None else (cfg.get("console_port") or 17891))
    return ConsoleServer((host, bind_port), cfg, store)


def serve_console(cfg: Dict[str, Any], store: Any) -> None:
    server = make_server(cfg, store)
    print(f"model-bridge 控制台 → {console_url(cfg)}  （仅本机访问）", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
