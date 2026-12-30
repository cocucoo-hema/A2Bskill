"""OAuth2 helpers shared by the device-code A-ends (Qwen / Kimi, …).

Pure stdlib. Ported from the open-source implementations (AIClient-2-API's
``qwen-oauth.js``, CLIProxyAPI's ``internal/auth/kimi``) — the endpoints and
field names follow RFC 8628 device flow; verify against the real platform
before shipping (see references/a-end.md).
"""

from __future__ import annotations

import base64
import hashlib
import json
import secrets
import time
from typing import Any, Dict, Optional
from urllib.parse import quote_plus

from . import net


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def new_code_verifier() -> str:
    """PKCE code_verifier (RFC 7636): 43-128 chars, urlsafe base64."""
    return _b64url(secrets.token_bytes(32))


def code_challenge(verifier: str) -> str:
    """PKCE code_challenge: base64url(sha256(code_verifier))."""
    return _b64url(hashlib.sha256(verifier.encode("ascii")).digest())


def form_encode(data: Dict[str, Any]) -> str:
    return "&".join(f"{k}={quote_plus(str(v))}" for k, v in data.items())


def oauth_request(method: str, url: str, *, form: Optional[Dict[str, Any]] = None,
                  headers: Optional[Dict[str, str]] = None, timeout: float = 30.0):
    """POST/GET with ``application/x-www-form-urlencoded`` body."""
    hdrs = dict(headers or {})
    if form is None:
        return net.request(method, url, headers=hdrs, timeout=timeout)
    hdrs.setdefault("Content-Type", "application/x-www-form-urlencoded")
    hdrs.setdefault("Accept", "application/json")
    return net.request(method, url, body=form_encode(form), headers=hdrs, timeout=timeout)


def oauth_error_text(status: int, raw: bytes) -> str:
    """Human-readable message from an OAuth error response."""
    try:
        obj = json_loads(raw)
    except Exception:                                     # noqa: BLE001
        text = raw.decode("utf-8", "replace").strip()
        return f"HTTP {status} {text[:200]}" if text else f"HTTP {status}"
    err = str((obj or {}).get("error") or "")
    desc = str((obj or {}).get("error_description") or "")
    if err:
        return f"HTTP {status} {err} {desc}".strip()
    return f"HTTP {status} {desc or str(obj)[:200]}"


def json_loads(raw: bytes) -> Any:
    import json
    return json.loads(raw.decode("utf-8"))


def device_code_start(url: str, *, client_id: str, scope: str,
                      use_pkce: bool = True) -> Dict[str, Any]:
    """Request a device code (RFC 8628). Returns the parsed response plus the
    PKCE verifier generated locally (callers must keep it for the poll)."""
    form = {"client_id": client_id, "scope": scope}
    verifier = ""
    if use_pkce:
        verifier = new_code_verifier()
        form["code_challenge"] = code_challenge(verifier)
        form["code_challenge_method"] = "S256"
    status, _headers, raw = oauth_request("POST", url, form=form)
    if status != 200:
        raise net.NetworkError(f"设备码申请失败：{oauth_error_text(status, raw)}")
    obj = json_loads(raw) or {}
    if not obj.get("device_code"):
        raise net.NetworkError("设备码响应缺少 device_code 字段")
    return {
        "device_code": str(obj["device_code"]),
        "user_code": str(obj.get("user_code") or ""),
        "verification_uri": str(obj.get("verification_uri") or ""),
        "verification_uri_complete": str(obj.get("verification_uri_complete") or ""),
        "interval": float(obj.get("interval") or 5) or 5.0,
        "expires_in": float(obj.get("expires_in") or 300) or 300.0,
        "code_verifier": verifier,
    }


def device_code_poll(url: str, *, device_code: str, code_verifier: str = "",
                     interval: float = 5.0, expires_in: float = 300.0,
                     max_wait: Optional[float] = None):
    """Poll the token endpoint until granted.

    Returns ``(tokens, error)`` — exactly one is meaningful: ``tokens`` holds
    ``access_token/refresh_token/expires_in/scope`` on success; ``error`` holds
    the failure reason on abort. Never raises for ``authorization_pending`` /
    ``slow_down`` (those just keep polling, with a slowed interval).
    """
    deadline = time.time() + (max_wait if max_wait else expires_in)
    wait = max(interval, 5.0)
    while time.time() < deadline:
        form: Dict[str, Any] = {
            "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
            "device_code": device_code,
        }
        if code_verifier:
            form["code_verifier"] = code_verifier
        try:
            status, _headers, raw = oauth_request("POST", url, form=form)
        except net.NetworkError as exc:
            time.sleep(wait)                              # transient transport error: back off, keep polling
            continue
        if status == 200:
            try:
                obj = json_loads(raw) or {}
            except Exception:                               # noqa: BLE001
                return None, "令牌响应不是合法 JSON"
            if obj.get("access_token"):
                return obj, None
            return None, f"令牌响应缺少 access_token：{str(obj)[:200]}"
        try:
            obj = json_loads(raw) or {}
        except Exception:                                   # noqa: BLE001
            obj = {}
        err = str(obj.get("error") or "")
        if err == "authorization_pending":
            time.sleep(wait)
            continue
        if err == "slow_down":
            wait += 5.0
            time.sleep(wait)
            continue
        if err in ("expired_token", "access_denied"):
            return None, f"授权未完成：{err}（{obj.get('error_description') or ''}）"
        return None, oauth_error_text(status, raw)
    return None, "等待授权超时：请重新发起授权"
