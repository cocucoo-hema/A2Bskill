"""A-end adapters.

One adapter = one upstream platform. The gateway and console never talk to an
upstream directly; they only call these hooks, so switching A-end means
editing this file (plus ``upstream`` in config.json), never the gateway.

Hooks
  auth_headers / fetch_models / fetch_quota   — always used by the gateway
  capabilities()                              — which console features apply
  login_password / send_sms / submit_sms      — optional in-console login/register
  checkin                                     — optional daily reward claim

To add a platform:
1. create ``class XxxProvider(Provider)`` and override the hooks you need;
2. register it in ``make_provider`` by ``cfg["platform"]``;
3. verify with: GET /v1/models → POST /v1/chat/completions (stream + not).
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

from . import net


class ProviderError(RuntimeError):
    """Business/transport failure talking to the A-end."""


class AuthExpired(ProviderError):
    """The stored credential is no longer accepted (HTTP 401/403)."""


class Provider:
    """Base adapter. Override the hooks that differ per platform."""

    name = "generic"

    def __init__(self, cfg: Dict[str, Any]):
        self.cfg = cfg
        self.up = cfg.get("upstream") or {}

    # ------------------------------------------------------------ URLs
    def _base(self) -> str:
        return str(self.up.get("base_url") or "").rstrip("/")

    def url(self, key: str) -> str:
        path = str(self.up.get(key) or "")
        if path.startswith("http://") or path.startswith("https://"):
            return path
        return self._base() + "/" + path.lstrip("/")

    def models_url(self) -> str:
        return self.url("models_path")

    def chat_url(self) -> str:
        return self.url("chat_path")

    # ------------------------------------------------------------ auth
    def auth_headers(self, account: "object") -> Dict[str, str]:
        """Headers that authenticate one upstream request."""
        headers: Dict[str, str] = {}
        token = getattr(account, "token", "") or ""
        mode = str(self.up.get("auth") or "bearer").lower()
        if token and mode == "bearer":
            headers["Authorization"] = "Bearer " + token
        elif token and mode == "header":
            header = str(self.up.get("auth_header") or "Authorization")
            headers[header] = str(self.up.get("auth_prefix") or "") + token
        for key, value in (self.up.get("extra_headers") or {}).items():
            headers[str(key)] = str(value)
        ident_header = self.up.get("identity_header")
        device_id = (getattr(account, "identity", None) or {}).get("device_id")
        if ident_header and device_id:
            headers[str(ident_header)] = str(device_id)
        return headers

    # --------------------------------------------------------- wire protocol
    def prepare_chat(self, payload: Dict[str, Any]) -> Tuple[Dict[str, Any], Dict[str, str]]:
        """Rewrite the chat request before it is forwarded.

        Most A-ends are OpenAI-shaped and need no change (identity pass-through).
        Platforms whose chat payload differs (different field names, extra
        required keys, tool-call bridging, …) override this hook and return the
        body to send plus any per-request headers.
        """
        return payload, {}

    def parse_chat(self, obj: Dict[str, Any], model: str) -> Dict[str, Any]:
        """Adapt a non-stream chat response into the OpenAI shape.

        Default: already OpenAI-shaped — returned untouched. Platforms that answer
        with a different envelope override this (they must keep ``choices`` so the
        gateway relays a consistent response to the B-end).
        """
        return obj

    # ----------------------------------------------------------- model API
    def fetch_models(self, account: "object") -> List[Dict[str, Any]]:
        status, _headers, parsed = net.request_json(
            "GET", self.models_url(), headers=self.auth_headers(account), timeout=15)
        if status in (401, 403):
            raise AuthExpired(f"上游拒绝登录态（HTTP {status}）")
        if status != 200:
            raise ProviderError(f"模型列表接口失败（HTTP {status}）")
        items = parsed.get("data") if isinstance(parsed, dict) else parsed
        models: List[Dict[str, Any]] = []
        for item in items or []:
            if isinstance(item, str):
                models.append({"id": item, "object": "model", "owned_by": self.name})
            elif isinstance(item, dict) and item.get("id"):
                models.append({"id": str(item["id"]), "object": "model",
                               "owned_by": str(item.get("owned_by") or self.name)})
        return models

    def fetch_quota(self, account: "object") -> Optional[Dict[str, Any]]:
        """Return a small JSON-serialisable quota snapshot, or None if the
        platform exposes no quota API."""
        return None

    def renew(self, account: "object") -> bool:
        """Refresh the credential in place before it expires.

        Return True when ``account.token`` was updated. Default: unsupported —
        the console then shows 「到期需重新录入凭据」 instead of retrying.
        """
        return False

    # ------------------------------------------------- console login/register
    def capabilities(self) -> Dict[str, bool]:
        """Which optional console features this A-end supports."""
        return {
            "password_login": False,   # 手机号/账号 + 密码登录
            "sms_login": False,        # 短信验证码登录
            "register": False,         # 控制台内注册（手机号 + 验证码 + 密码）
            "set_password": False,     # 给已有账号设置密码
            "checkin": False,          # 每日签到/每日奖励
        }

    def login_password(self, phone: str, password: str) -> Dict[str, Any]:
        """→ ``{"token": ..., "label": ...}``. Raise ProviderError on failure."""
        raise ProviderError("该平台不支持在控制台密码登录：请到官网或客户端登录后，把登录凭据粘贴到控制台。")

    def send_sms(self, purpose: str, phone: str,
                 identity: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Send an SMS code. ``purpose`` ∈ login | register | set_password.
        → ``{"msgid": ..., "identity": ...}``; the console keeps both for the
        follow-up call (identity must stay the same between send and verify)."""
        raise ProviderError("该平台不支持在控制台发送验证码。")

    def submit_sms(self, purpose: str, phone: str, code: str, msgid: str,
                   password: str = "",
                   identity: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Verify the SMS code. For ``register`` / ``set_password`` the new
        password is set before logging in.
        → ``{"token": ..., "label": ..., "name": ..., "identity": ...}``."""
        raise ProviderError("该平台不支持在控制台校验验证码。")

    # ------------------------------------------------------------- rewards
    def checkin(self, account: "object") -> Dict[str, Any]:
        """Claim today's reward (if any).

        Return ``{"ok": bool, "claimed": bool, "status": "claimed"|"available"|"",
        "amount": int, "error": str, "quota": {...}?}``. The console/gateway
        persist the result and throttle retries — never raise for a plain
        "not eligible".
        """
        return {"ok": False, "claimed": False, "status": "", "amount": 0,
                "error": "该平台不支持每日签到"}

    def post_register(self, account: "object") -> Optional[Dict[str, Any]]:
        """Optional hook run right after an in-console registration (e.g.
        claiming newbie tasks). Return ``{"claimed_points": int, ...}``."""
        return None


class OpenAICompatible(Provider):
    """An A-end exposing OpenAI-style ``/chat/completions`` + ``/models``.

    Covers platforms that hand out a base URL + key/token, and any platform
    whose traffic was traced to an OpenAI-shaped API.
    """

    name = "openai-compatible"


def make_provider(cfg: Dict[str, Any]) -> Provider:
    """Factory — add ``if platform == "xxx": return XxxProvider(cfg)`` here."""
    platform = str(cfg.get("platform") or "").lower()
    if platform == "loomy":
        from .loomy import LoomyProvider                 # noqa: PLC0415
        return LoomyProvider(cfg)
    if platform == "qwen":
        from .qwen import QwenProvider                   # noqa: PLC0415
        return QwenProvider(cfg)
    if platform == "kimi":
        from .kimi import KimiProvider                   # noqa: PLC0415
        return KimiProvider(cfg)
    if platform == "iflow":
        from .iflow import IflowProvider                 # noqa: PLC0415
        return IflowProvider(cfg)
    if platform == "zcode":
        from .zcode import ZcodeProvider                 # noqa: PLC0415
        return ZcodeProvider(cfg)
    if platform == "trae":
        from .trae import TraeProvider                   # noqa: PLC0415
        return TraeProvider(cfg)
    return OpenAICompatible(cfg)
