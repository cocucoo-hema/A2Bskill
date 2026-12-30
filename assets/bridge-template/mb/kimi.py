"""Kimi (Moonshot AI, kimi.com 客户端) adapter.

Ported from the open-source implementation CLIProxyAPI
(``internal/auth/kimi`` + ``internal/runtime/executor/kimi_executor.go``);
device-code flow follows RFC 8628. **未在本机真机验证** — 现场接入前按
references/a-end.md 的探测步骤核实。

Flow
----
1. console 发起：POST ``https://auth.kimi.com/api/oauth/device_authorization``
   → device_code + 授权 URL；
2. 用户在浏览器/kimi 客户端完成授权；
3. console 轮询 ``https://auth.kimi.com/api/oauth/token`` 拿
   access_token / refresh_token；
4. 模型请求（``https://api.kimi.com/coding/v1``）：
   ``Authorization: Bearer <access_token>``，另带
   ``X-Msh-Platform / X-Msh-Version / X-Msh-Device-Name / X-Msh-Device-Model /
   X-Msh-Device-Id``（设备标识，每账号稳定，来自 account.identity）；
5. access_token 过期前用 refresh_token 续期（``provider.renew``）。
"""

from __future__ import annotations

import json
import platform as _platform
import socket
import time
from typing import Any, Dict, Optional

from . import net, oauth
from .providers import AuthExpired, Provider, ProviderError

KIMI_OAUTH_HOST = "https://auth.kimi.com"
KIMI_API_BASE = "https://api.kimi.com/coding/v1"
KIMI_CLIENT_ID = "17e5f671-d194-4dfb-9706-5516cb48c098"
KIMI_VERSION = "1.0.0"

KIMI_MODEL_LIST = [
    "kimi-k2",
    "kimi-k2-turbo-preview",
    "kimi-latest",
    "moonshot-v1-8k",
    "moonshot-v1-32k",
    "moonshot-v1-128k",
]


def _device_model() -> str:
    machine = _platform.machine()
    system = _platform.system().lower()
    return f"{system}-{machine}"


class KimiProvider(Provider):
    """Kimi 设备码 OAuth → OpenAI-compatible coding API."""

    name = "kimi"

    def _oauth_host(self) -> str:
        return str(self.up.get("oauth_base_url") or KIMI_OAUTH_HOST).rstrip("/")

    def _api_base(self) -> str:
        return str(self.up.get("base_url") or KIMI_API_BASE).rstrip("/")

    def _identity(self, account: Any) -> Dict[str, Any]:
        if getattr(account, "identity", None) is None:
            account.identity = {}
        identity = account.identity
        device_id = str(identity.get("device_id") or "")
        if not device_id:
            device_id = "mb-" + oauth.new_code_verifier().replace("-", "").replace("_", "")[:16]
            identity["device_id"] = device_id
        return identity

    # ------------------------------------------------------------ auth
    def auth_headers(self, account: Any) -> Dict[str, str]:
        headers = super().auth_headers(account)
        identity = self._identity(account)
        headers["X-Msh-Platform"] = "model-bridge"
        headers["X-Msh-Version"] = str(self.cfg.get("kimi_version") or KIMI_VERSION)
        headers["X-Msh-Device-Name"] = str(identity.get("device_name") or socket.gethostname() or "unknown")
        headers["X-Msh-Device-Model"] = str(identity.get("device_model") or _device_model())
        headers["X-Msh-Device-Id"] = str(identity["device_id"])
        return headers

    def models_url(self) -> str:
        return self._api_base() + "/models"

    def chat_url(self) -> str:
        return self._api_base() + "/chat/completions"

    # ------------------------------------------------ OAuth (device flow)
    def start_device_login(self) -> Dict[str, Any]:
        try:
            dc = oauth.device_code_start(
                self._oauth_host() + "/api/oauth/device_authorization",
                client_id=KIMI_CLIENT_ID, scope="openid profile email")
        except net.NetworkError as exc:
            raise ProviderError(f"Kimi 设备码申请失败：{exc}") from exc
        auth_url = dc.get("verification_uri_complete") or dc.get("verification_uri")
        if not auth_url:
            raise ProviderError("Kimi 设备码响应缺少授权地址")
        return {"auth_url": auth_url, "user_code": dc.get("user_code"),
                "device_code": dc.get("device_code"),
                "code_verifier": dc.get("code_verifier"),
                "expires_in": dc.get("expires_in", 900),
                "interval": dc.get("interval", 5)}

    def poll_device_login(self, device_code: str, code_verifier: str = "",
                          max_wait: Optional[float] = None) -> Dict[str, Any]:
        tokens, err = oauth.device_code_poll(
            self._oauth_host() + "/api/oauth/token",
            device_code=device_code, code_verifier=code_verifier,
            max_wait=max_wait)
        if err:
            raise ProviderError("Kimi 授权未完成：" + err)
        identity = {
            "device_id": "mb-" + oauth.new_code_verifier().replace("-", "").replace("_", "")[:16],
            "refresh_token": str(tokens.get("refresh_token") or ""),
            "expires_in": float(tokens.get("expires_in") or 0),
            "obtained_at": time.time(),
        }
        return {
            "token": str(tokens.get("access_token") or ""),
            "label": "Kimi 账号",
            "name": str(tokens.get("email") or "kimi-user"),
            "identity": identity,
        }

    def renew(self, account: Any) -> bool:
        identity = dict(getattr(account, "identity", None) or {})
        refresh = str(identity.get("refresh_token") or "")
        if not refresh:
            return False
        form = {
            "grant_type": "refresh_token",
            "refresh_token": refresh,
            "client_id": KIMI_CLIENT_ID,
        }
        try:
            status, _headers, raw = oauth.oauth_request(
                "POST", self._oauth_host() + "/api/oauth/token", form=form)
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
                raise AuthExpired(f"Kimi 上游拒绝登录态（HTTP {status}），请重新授权")
            if status == 200 and isinstance(obj, dict):
                items = obj.get("data")
                if isinstance(items, list) and items:
                    models = [{"id": str(m.get("id")), "object": "model",
                               "owned_by": "kimi"} for m in items
                              if isinstance(m, dict) and m.get("id")]
                    if models:
                        return models
        except AuthExpired:
            raise
        except (net.NetworkError, ProviderError):
            pass                                            # 兜底：用内置清单
        return [{"id": mid, "object": "model", "owned_by": "kimi"}
                for mid in KIMI_MODEL_LIST]

    # ------------------------------------------------------------ caps
    def capabilities(self) -> Dict[str, bool]:
        return {"device_login": True, "password_login": False,
                "sms_login": False, "register": False,
                "set_password": False, "checkin": False}
