"""Qwen Code (通义千问) adapter.

Ported from the open-source implementation AIClient-2-API
(``src/auth/qwen-oauth.js`` + ``src/providers/openai/qwen-core.js``);
endpoints/headers follow the Qwen OAuth device-code flow. **未在本机
真机验证** — 现场接入前按 references/a-end.md 的探测步骤核实。

Flow
----
1. console 发起：POST ``https://chat.qwen.ai/api/v1/oauth2/device/code``
   （PKCE S256 + client_id）→ 拿 device_code + 授权 URL；
2. 用户在浏览器/客户端完成授权；
3. console 轮询 ``https://chat.qwen.ai/api/v1/oauth2/token`` 拿
   access_token / refresh_token / resource_url；
4. 请求头（portal.qwen.ai/v1）：``Authorization: Bearer <access_token>``、
   ``X-DashScope-CacheControl: enable``、``X-DashScope-UserAgent:
   QwenCode/<版本>``、``X-DashScope-AuthType: qwen-oauth``；
5. access_token 过期前用 refresh_token 续期（``provider.renew``）。
"""

from __future__ import annotations

import json
import time
from typing import Any, Dict, Optional

from . import net, oauth
from .providers import AuthExpired, Provider, ProviderError

QWEN_OAUTH_BASE = "https://chat.qwen.ai"
QWEN_API_BASE = "https://portal.qwen.ai/v1"
QWEN_CLIENT_ID = "f0304373b74a44d2b584a3fb70ca9e56"
QWEN_SCOPE = "openid profile email model.completion"
QWEN_VERSION = "0.2.1"

#: 官方客户端内置模型列表（portal/models 不可用时的兜底，来源同上）
QWEN_MODEL_LIST = [
    "qwen3-coder-plus",
    "qwen3-coder-flash",
    "qwen3-max",
    "qwen3-vl-plus",
    "qwen3.5-plus",
    "qwen3-max-preview",
]


def _user_agent(cfg: Dict[str, Any]) -> str:
    version = str(cfg.get("qwen_version") or QWEN_VERSION)
    import platform as _platform
    return f"QwenCode/{version} ({_platform.system()}; {_platform.machine()})"


class QwenProvider(Provider):
    """Qwen Code OAuth (device-code) → OpenAI-compatible portal API."""

    name = "qwen"

    def _oauth_base(self) -> str:
        return str(self.up.get("oauth_base_url") or QWEN_OAUTH_BASE).rstrip("/")

    def _api_base(self) -> str:
        return str(self.up.get("base_url") or QWEN_API_BASE).rstrip("/")

    # ------------------------------------------------------------ auth
    def auth_headers(self, account: Any) -> Dict[str, str]:
        headers = super().auth_headers(account)
        headers["X-DashScope-CacheControl"] = "enable"
        headers["X-DashScope-UserAgent"] = _user_agent(self.cfg)
        headers["X-DashScope-AuthType"] = "qwen-oauth"
        return headers

    def models_url(self) -> str:
        return self._api_base() + "/models"

    def chat_url(self) -> str:
        return self._api_base() + "/chat/completions"

    # ------------------------------------------------ OAuth (device flow)
    def start_device_login(self) -> Dict[str, Any]:
        """Step 1: request a device code. → auth URL + polling params."""
        try:
            dc = oauth.device_code_start(
                self._oauth_base() + "/api/v1/oauth2/device/code",
                client_id=QWEN_CLIENT_ID, scope=QWEN_SCOPE)
        except net.NetworkError as exc:
            raise ProviderError(f"Qwen 设备码申请失败：{exc}") from exc
        auth_url = dc.get("verification_uri_complete") or dc.get("verification_uri")
        if not auth_url:
            raise ProviderError("Qwen 设备码响应缺少授权地址")
        return {"auth_url": auth_url, "user_code": dc.get("user_code"),
                "device_code": dc.get("device_code"),
                "code_verifier": dc.get("code_verifier"),
                "expires_in": dc.get("expires_in", 300),
                "interval": dc.get("interval", 5)}

    def poll_device_login(self, device_code: str, code_verifier: str = "",
                          max_wait: Optional[float] = None) -> Dict[str, Any]:
        """Step 3: poll until the user approves. → login result."""
        tokens, err = oauth.device_code_poll(
            self._oauth_base() + "/api/v1/oauth2/token",
            device_code=device_code, code_verifier=code_verifier,
            max_wait=max_wait)
        if err:
            raise ProviderError("Qwen 授权未完成：" + err)
        identity = {
            "refresh_token": str(tokens.get("refresh_token") or ""),
            "resource_url": str(tokens.get("resource_url") or self._api_base()),
            "expires_in": float(tokens.get("expires_in") or 0),
            "obtained_at": time.time(),
        }
        return {
            "token": str(tokens.get("access_token") or ""),
            "label": "Qwen Code 账号",
            "name": str(tokens.get("email") or tokens.get("sub") or "qwen-user"),
            "identity": identity,
        }

    def renew(self, account: Any) -> bool:
        """Refresh the access_token with the stored refresh_token."""
        identity = getattr(account, "identity", None) or {}
        refresh = str(identity.get("refresh_token") or "")
        if not refresh:
            return False
        form = {
            "grant_type": "refresh_token",
            "refresh_token": refresh,
            "client_id": QWEN_CLIENT_ID,
        }
        try:
            status, _headers, raw = oauth.oauth_request(
                "POST", self._oauth_base() + "/api/v1/oauth2/token", form=form)
        except net.NetworkError:
            return False
        if status != 200:
            return False
        try:
            obj = json.loads(raw.decode("utf-8")) or {}
        except Exception:                                   # noqa: BLE001
            return False
        if not obj.get("access_token"):
            return False
        account.token = str(obj["access_token"])
        identity["refresh_token"] = str(obj.get("refresh_token") or refresh)
        if obj.get("resource_url"):
            identity["resource_url"] = str(obj["resource_url"])
        if obj.get("expires_in"):
            identity["expires_in"] = float(obj["expires_in"])
        identity["obtained_at"] = time.time()
        account.identity = identity
        return True

    # ------------------------------------------------------------ models
    def fetch_models(self, account: Any) -> list:
        try:
            status, _h, obj = net.request_json(
                "GET", self.models_url(), headers=self.auth_headers(account), timeout=15)
            if status in (401, 403):
                raise AuthExpired(f"Qwen 上游拒绝登录态（HTTP {status}），请重新授权")
            if status == 200 and isinstance(obj, dict):
                items = obj.get("data")
                if isinstance(items, list) and items:
                    models = [{"id": str(m.get("id")), "object": "model",
                               "owned_by": "qwen"} for m in items
                              if isinstance(m, dict) and m.get("id")]
                    if models:
                        return models
        except AuthExpired:
            raise
        except (net.NetworkError, ProviderError):
            pass                                            # 兜底：用内置清单
        return [{"id": mid, "object": "model", "owned_by": "qwen"}
                for mid in QWEN_MODEL_LIST]

    # ------------------------------------------------------------ caps
    def capabilities(self) -> Dict[str, bool]:
        return {"device_login": True, "password_login": False,
                "sms_login": False, "register": False,
                "set_password": False, "checkin": False}
