"""Loomy (iFlytek) A-end adapter — the verified reference implementation.

Three services are involved (all plain HTTPS + JSON, no third-party packages):

* **model gateway** ``https://loomyad.xunfei.cn/api/v1`` — OpenAI-compatible
  ``/models`` + ``/chat/completions``; headers need ``Authorization: Bearer
  <session>`` **and** ``token: <session>`` **and** ``traceparent`` (without
  the trace header requests hang until timeout) **and** ``loomy-version``.
* **account service** ``https://account.xfinfr.com`` — password / SMS login,
  phone registration, set-password, SMS codes.  Requests are signed with
  HMAC-SHA1 (``Authorization: account <ak>:<sig>``) and every body must be the
  envelope ``{"base": {...}, "param": {...}}`` with a fresh ``traceid``.
* **workspace service** ``https://loomy.xunfei.cn`` — live points summary and
  the daily check-in reward (same session token).

Everything the user owns stays local: the bridge only stores the resulting
session in ``accounts.json`` (0600).  Passwords / SMS codes are used for the
single request that needs them and never written to disk or logs.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import time
import uuid
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote

from . import net
from .checkin import business_date_now
from .providers import AuthExpired, Provider, ProviderError

# ------------------------------------------------------------------ defaults

MODEL_BASE = "https://loomyad.xunfei.cn/api/v1"
ACCOUNT_BASE = "https://account.xfinfr.com"
WORKSPACE_BASE = "https://loomy.xunfei.cn"
APPID = "GM3LOOMY"
#: client-shipped signing constants (override via config: loomy_ak_id / loomy_ak_secret)
AK_ID = "2thryby66wxi53sk"
AK_SECRET = "zsak6eadrbawz683wf5r3m2snrwj868r"
LOOMY_VERSION = "0.9.38"
CLIENT_UA = "Loomy|Desktop|Electron|macOS"
WEB_MODEL_ID = "Web"
CLIENT_VERSION = "1.0.0"
SESSION_EXPIRE_SECONDS = 14 * 24 * 3600

PHONE_RE = re.compile(r"^1\d{10}$")
CODE_RE = re.compile(r"^\d{4,8}$")
PWD_RE = re.compile(r"^.{6,32}$")

#: newbie tasks claimable through the API (sum = 10 000 points)
TASK_POINTS: Dict[str, int] = {
    "first_message": 500,
    "pick_skill": 1000,
    "generate_ppt": 1500,
    "set_schedule": 1000,
    "install_skill": 1500,
    "configure_remote": 1000,
    "create_soul": 1500,
    "share_soul": 2000,
}


# ---------------------------------------------------------------- RSA (stdlib)


def _read_der(buf: bytes, pos: int) -> Tuple[int, int, int]:
    """Minimal DER reader → ``(tag, header_len, content_len)``."""
    tag = buf[pos]
    pos += 1
    if pos >= len(buf):
        raise ValueError("truncated DER")
    length = buf[pos]
    pos += 1
    if length & 0x80:
        n = length & 0x7F
        if n == 0 or n > 4:
            raise ValueError("unsupported DER length")
        length = int.from_bytes(buf[pos:pos + n], "big")
        pos += n
    return tag, pos, length


def der_to_numbers(der: bytes) -> Tuple[int, int]:
    """Extract ``(modulus, exponent)`` from a DER SubjectPublicKeyInfo blob."""
    tag, pos, _ = _read_der(der, 0)                 # outer SEQUENCE
    if tag != 0x30:
        raise ValueError("not a DER SEQUENCE")
    tag, pos, alg_len = _read_der(der, pos)         # AlgorithmIdentifier
    if tag != 0x30:
        raise ValueError("missing AlgorithmIdentifier")
    pos += alg_len
    tag, body, _length = _read_der(der, pos)        # BIT STRING
    if tag != 0x03:
        raise ValueError("missing BIT STRING")
    if der[body] != 0x00:
        raise ValueError("unexpected unused bits in BIT STRING")
    pos = body + 1
    tag, pos, _ = _read_der(der, pos)               # RSAPublicKey SEQUENCE
    if tag != 0x30:
        raise ValueError("missing RSAPublicKey")
    vals: List[int] = []
    for _ in range(2):                              # INTEGER n, INTEGER e
        tag, body, length = _read_der(der, pos)
        if tag != 0x02:
            raise ValueError("expected INTEGER")
        vals.append(int.from_bytes(der[body:body + length], "big"))
        pos = body + length
    return vals[0], vals[1]


def rsa_encrypt(pubkey_der_b64: str, plaintext: str,
                rng: Optional[bytes] = None) -> str:
    """RSA/PKCS#1 v1.5 encrypt ``plaintext`` → base64 ciphertext."""
    der = base64.b64decode(pubkey_der_b64 + "=" * (-len(pubkey_der_b64) % 4))
    n, e = der_to_numbers(der)
    k = (n.bit_length() + 7) // 8
    msg = plaintext.encode("utf-8")
    if len(msg) > k - 11:
        raise ValueError(f"message too long for RSA-{k * 8}")
    ps_len = k - len(msg) - 3
    while True:
        ps = rng if rng is not None else os.urandom(ps_len)
        if len(ps) != ps_len:
            raise ValueError("rng produced wrong length")
        if 0 not in ps:
            break
    block = b"\x00\x02" + ps + b"\x00" + msg
    c = pow(int.from_bytes(block, "big"), e, n)
    return base64.b64encode(c.to_bytes(k, "big")).decode()


# --------------------------------------------------------- HMAC-SHA1 signing

_EXTRA_ESCAPES = {"!": "%21", "'": "%27", "(": "%28", ")": "%29", "*": "%2A"}


def _escape(value: str) -> str:
    out = quote(str(value), safe="-_.~")
    for raw, enc in _EXTRA_ESCAPES.items():
        out = out.replace(raw, enc)
    return out


def _content_md5(body: str) -> str:
    if not body:
        return ""
    return base64.b64encode(hashlib.md5(body.encode("utf-8")).digest()).decode()


def _escaped_path(path: str) -> str:
    p = path if path.startswith("/") else "/" + path
    if len(p) > 1 and p.endswith("/"):
        p = p[:-1]
    return "/".join(_escape(seg) if seg else "" for seg in p.split("/"))


def string_to_sign(*, method: str, path: str, body: str = "",
                   content_type: str = "application/json",
                   date: str, nonce: str) -> str:
    """Nine-line canonical string — the last two lines stay empty."""
    return "\n".join([
        method.upper(),
        _escaped_path(path),
        "",                     # escaped query (none for our POST calls)
        _content_md5(body),
        content_type,
        date,
        nonce,
        "",                     # signed headers (no x-* headers)
        "",                     # canonicalized headers
    ])


def build_headers(access_key_id: str, access_key_secret: str, *,
                  method: str, path: str, body: str = "",
                  content_type: str = "application/json") -> Dict[str, str]:
    """Full header set for one account-service request."""
    date = time.strftime("%a, %d %b %Y %H:%M:%S GMT", time.gmtime())
    nonce = str(uuid.uuid4())
    digest = hmac.new(access_key_secret.encode("utf-8"),
                      string_to_sign(method=method, path=path, body=body,
                                     content_type=content_type,
                                     date=date, nonce=nonce).encode("utf-8"),
                      hashlib.sha1).digest()
    signature = base64.b64encode(digest).decode()
    headers = {
        "Authorization": f"account {access_key_id}:{signature}",
        "Date": date,
        "Nonce": nonce,
        "Content-Type": content_type,
    }
    md5 = _content_md5(body)
    if md5:
        headers["Content-MD5"] = md5
    return headers


# ------------------------------------------------------------------- helpers


def new_identity() -> Dict[str, Any]:
    """One account = one stable device-ish identity (devid / ua / modelid)."""
    return {
        "devid": "web-" + uuid.uuid4().hex[:16],
        "ua": CLIENT_UA,
        "modelid": WEB_MODEL_ID,
        "version": CLIENT_VERSION,
        "campus_device_id": "loomy-campus-" + uuid.uuid4().hex,
        "created_at": int(time.time()),
    }


def mask_phone(phone: str) -> str:
    phone = str(phone or "")
    return f"{phone[:3]}****{phone[-4:]}" if PHONE_RE.match(phone) else phone


def check_phone(phone: str) -> str:
    phone = str(phone or "").strip()
    if not PHONE_RE.match(phone):
        raise ProviderError("请输入 11 位中国大陆手机号")
    return phone


def check_code(code: str) -> str:
    code = str(code or "").strip()
    if not CODE_RE.match(code):
        raise ProviderError("请输入短信里的数字验证码")
    return code


def check_password(password: str) -> str:
    password = str(password or "")
    if not PWD_RE.match(password):
        raise ProviderError("密码长度需为 6~32 位")
    return password


def friendly_claim_error(message: str) -> str:
    """Translate upstream reward error codes into clear Chinese messages."""
    if "FREE_REWARD_REJECTED" in message:
        return "当前账号暂不满足领取条件"
    if "FREE_REWARD_VERIFICATION_REQUIRED" in message:
        return "需要安全验证（请在 Loomy 客户端中领取）"
    if ("FREE_REWARD_VERIFICATION_INVALID" in message
            or "FREE_REWARD_VERIFICATION_CANCELLED" in message):
        return "安全验证未通过或已过期"
    if "FREE_REWARD_VERIFICATION_UNAVAILABLE" in message:
        return "安全验证服务暂时不可用，请稍后重试"
    return message


def _extract_session(payload: Dict[str, Any]) -> Dict[str, str]:
    node = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    if not isinstance(node, dict):
        raise ProviderError("登录响应结构异常，请稍后重试")
    session = str(node.get("session") or "")
    if not session:
        raise ProviderError("登录成功但上游未返回 session，请稍后重试")
    return {
        "session": session,
        "userid": str(node.get("userid") or node.get("userId") or ""),
        "phone": str(node.get("phone") or node.get("loginid") or ""),
    }


# ------------------------------------------------------------------ provider


class LoomyProvider(Provider):
    name = "loomy"

    def __init__(self, cfg: Dict[str, Any]):
        super().__init__(cfg)
        self.account_base = str(cfg.get("loomy_account_base") or ACCOUNT_BASE).rstrip("/")
        self.workspace_base = str(cfg.get("loomy_workspace_base") or WORKSPACE_BASE).rstrip("/")
        self.appid = str(cfg.get("loomy_appid") or APPID)
        self.ak_id = str(cfg.get("loomy_ak_id") or AK_ID)
        self.ak_secret = str(cfg.get("loomy_ak_secret") or AK_SECRET)
        self.version = str(cfg.get("loomy_version") or LOOMY_VERSION)

    # ------------------------------------------------------------ headers
    def auth_headers(self, account: "object") -> Dict[str, str]:
        token = str(getattr(account, "token", "") or "")
        headers = super().auth_headers(account)
        if token:
            headers["Authorization"] = "Bearer " + token
            headers["token"] = token
        headers["traceparent"] = ("00-" + uuid.uuid4().hex + "-"
                                  + uuid.uuid4().hex[:16] + "-01")
        headers["loomy-version"] = self.version
        return headers

    def fetch_quota(self, account: "object") -> Optional[Dict[str, Any]]:
        status, _h, obj = net.request_json(
            "GET", self._base() + "/points/records?record_type=all&page_no=1&page_size=1",
            headers=self.auth_headers(account), timeout=15)
        if status in (401, 403):
            raise AuthExpired(f"额度接口拒绝登录态（HTTP {status}）")
        if status != 200 or not isinstance(obj, dict):
            return None
        data = obj.get("data") if isinstance(obj.get("data"), dict) else {}
        return {
            "balance": data.get("balance"),
            "daily_balance": data.get("dailyBalance"),
            "available": data.get("availableBalance"),
        }

    # ------------------------------------------------- account service
    def _identity(self, source: Any) -> Dict[str, Any]:
        raw = source if isinstance(source, dict) else (getattr(source, "identity", None) or {})
        ident = dict(raw)
        if not ident.get("devid"):
            ident["devid"] = str(ident.get("device_id") or ("web-" + uuid.uuid4().hex[:16]))
        ident.setdefault("ua", CLIENT_UA)
        ident.setdefault("modelid", WEB_MODEL_ID)
        ident.setdefault("version", CLIENT_VERSION)
        return ident

    def _envelope(self, identity: Any) -> Dict[str, str]:
        ident = self._identity(identity)
        return {
            "appid": self.appid,
            "modelid": str(ident.get("modelid") or WEB_MODEL_ID),
            "version": str(ident.get("version") or CLIENT_VERSION),
            "devid": str(ident.get("devid") or "web"),
            "ua": str(ident.get("ua") or CLIENT_UA),
            "traceid": uuid.uuid4().hex,       # the client regenerates it per request
        }

    def _acct_call(self, path: str, param: Dict[str, Any],
                   identity: Any = None, timeout: float = 30) -> Dict[str, Any]:
        body = {"base": self._envelope(identity), "param": param}
        body_str = json.dumps(body, ensure_ascii=False)
        headers = build_headers(self.ak_id, self.ak_secret,
                                method="POST", path=path, body=body_str)
        status, _h, raw = net.request("POST", self.account_base + path, headers=headers,
                                      body=body_str.encode("utf-8"), timeout=timeout)
        try:
            parsed = json.loads(raw.decode("utf-8")) if raw else {}
        except Exception as exc:                            # noqa: BLE001
            raise ProviderError(f"账号服务响应异常（HTTP {status}）") from exc
        if not isinstance(parsed, dict):
            raise ProviderError(f"账号服务响应异常（HTTP {status}）")
        code = str(parsed.get("code") or parsed.get("errorCode") or "")
        if code and code != "000000":
            msg = parsed.get("desc") or parsed.get("message") or code
            raise ProviderError(str(msg))
        if status >= 400:
            msg = parsed.get("message") or parsed.get("desc") or f"HTTP {status}"
            raise ProviderError(str(msg))
        return parsed

    def _login_by_password(self, phone: str, password: str,
                           identity: Dict[str, Any]) -> Dict[str, str]:
        got_key = self._acct_call("/login/account/getPuKey", {}, identity)
        data = got_key.get("data") if isinstance(got_key.get("data"), dict) else {}
        pukey, rcode = str(data.get("pukey") or ""), str(data.get("rcode") or "")
        if not pukey:
            raise ProviderError("上游未返回加密公钥，请稍后重试")
        payload = self._acct_call("/login/account/byPwd", {
            "loginid": phone,
            "password": rsa_encrypt(pukey, password),
            "rcode": rcode,
            "type": 1,
            "expire": SESSION_EXPIRE_SECONDS,
        }, identity)
        return _extract_session(payload)

    @staticmethod
    def _login_result(got: Dict[str, str], phone: str,
                      identity: Dict[str, Any], **extra: Any) -> Dict[str, Any]:
        out: Dict[str, Any] = {
            "token": got["session"],
            "label": mask_phone(phone),
            "name": phone,
            "identity": identity,
            "userid": got.get("userid", ""),
        }
        out.update(extra)
        return out

    # ------------------------------------------------- console login API
    def capabilities(self) -> Dict[str, bool]:
        return {"password_login": True, "sms_login": True, "register": True,
                "set_password": True, "checkin": True}

    def login_password(self, phone: str, password: str) -> Dict[str, Any]:
        phone = check_phone(phone)
        if not password:
            raise ProviderError("请输入密码（没有密码可先「设置密码」或「短信登录」）")
        identity = new_identity()
        got = self._login_by_password(phone, password, identity)
        return self._login_result(got, phone, identity)

    def send_sms(self, purpose: str, phone: str,
                 identity: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        phone = check_phone(phone)
        paths = {
            "login": "/login/phone/sendMsgCode",
            "register": "/register/phone/sendMsgCode",
            "set_password": "/userinfo/findPwdV2/sendMsgCode",
        }
        path = paths.get(purpose)
        if path is None:
            raise ProviderError("不支持的验证码用途：" + str(purpose))
        ident = self._identity(identity) if identity else new_identity()
        payload = self._acct_call(path, {"ccode": "86", "phone": phone, "expire": 300}, ident)
        data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
        msgid = str((data or {}).get("msgid") or payload.get("msgid") or "")
        if not msgid:
            raise ProviderError("上游未返回 msgid，请重试")
        return {"msgid": msgid, "identity": ident}

    def submit_sms(self, purpose: str, phone: str, code: str, msgid: str,
                   password: str = "",
                   identity: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        phone = check_phone(phone)
        code = check_code(code)
        ident = self._identity(identity) if identity else new_identity()
        if purpose == "login":
            payload = self._acct_call("/login/phone/checkCode", {
                "ccode": "86", "phone": phone, "mcode": code, "msgid": msgid,
                "expire": SESSION_EXPIRE_SECONDS,
            }, ident)
            got = _extract_session(payload)
            return self._login_result(got, phone, ident)

        if purpose == "register":
            password = check_password(password)
            checked = self._acct_call("/register/phone/checkCode", {
                "msgid": msgid, "mcode": code, "phone": phone}, ident)
            data = checked.get("data") if isinstance(checked.get("data"), dict) else checked
            pukey, rcode = str((data or {}).get("pukey") or ""), str((data or {}).get("rcode") or "")
            if not pukey or not rcode:
                raise ProviderError("验证码校验未返回加密参数，请重新获取验证码")
            self._acct_call("/register/phone/submit", {
                "phone": phone, "rcode": rcode,
                "password": rsa_encrypt(pukey, password)}, ident)
            got = self._login_by_password(phone, password, ident)
            return self._login_result(got, phone, ident, registered=True)

        if purpose == "set_password":
            password = check_password(password)
            checked = self._acct_call("/userinfo/findPwdV2/checkCode", {
                "msgid": msgid, "mcode": code, "phone": phone}, ident)
            data = checked.get("data") if isinstance(checked.get("data"), dict) else checked
            pukey, rcode = str((data or {}).get("pukey") or ""), str((data or {}).get("rcode") or "")
            if not pukey or not rcode:
                raise ProviderError("验证码校验未返回加密参数，请重新获取验证码")
            self._acct_call("/userinfo/findPwdV2/submitPwd", {
                "rcode": rcode, "password": rsa_encrypt(pukey, password)}, ident)
            got = self._login_by_password(phone, password, ident)
            return self._login_result(got, phone, ident, password_set=True)

        raise ProviderError("不支持的验证码用途：" + str(purpose))

    # -------------------------------------------------------- daily reward
    def _workspace(self, token: str, suffix: str,
                   payload: Optional[Dict[str, Any]] = None,
                   method: str = "GET", timeout: float = 25) -> Tuple[int, Any]:
        headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "token": token,
            "Origin": self.workspace_base,
        }
        status, _h, obj = net.request_json(
            method, self.workspace_base + "/api/workspace/" + suffix.lstrip("/"),
            headers=headers, body=payload, timeout=timeout)
        return status, obj

    def checkin(self, account: "object") -> Dict[str, Any]:
        token = str(getattr(account, "token", "") or "")
        if not token:
            return {"ok": False, "claimed": False, "status": "", "amount": 0,
                    "error": "没有可用登录态"}
        try:
            status, summary = self._workspace(token, "auth/points-summary")
        except Exception as exc:                            # noqa: BLE001
            return {"ok": False, "claimed": False, "status": "", "amount": 0,
                    "error": f"积分接口请求失败：{exc}"}
        if status in (401, 403):
            return {"ok": False, "claimed": False, "status": "", "amount": 0,
                    "error": "登录态已失效，请重新登录"}
        if status != 200 or not isinstance(summary, dict) or summary.get("success") is not True:
            msg = (summary or {}).get("message") if isinstance(summary, dict) else ""
            return {"ok": False, "claimed": False, "status": "", "amount": 0,
                    "error": str(msg or f"积分接口失败（HTTP {status}）")}
        data = summary.get("data") if isinstance(summary.get("data"), dict) else {}
        card = data.get("dailyCheckIn") if isinstance(data.get("dailyCheckIn"), dict) else {}
        today = business_date_now()
        amount = int(card.get("amount") or 0)
        state = str(card.get("status") or "")
        business_date = str(card.get("businessDate") or "")
        quota = _quota_from_summary(data)
        should_claim = (state == "available"
                        and (not business_date or business_date <= today))
        if not should_claim:
            return {"ok": True, "claimed": False, "status": state, "amount": amount,
                    "business_date": business_date, "error": "", "quota": quota}
        try:
            status2, res = self._workspace(token, "points/daily-check-in",
                                           {"businessDate": today}, method="POST")
        except Exception as exc:                            # noqa: BLE001
            return {"ok": False, "claimed": False, "status": state, "amount": amount,
                    "business_date": business_date, "error": f"签到请求失败：{exc}",
                    "quota": quota}
        if status2 != 200 or not isinstance(res, dict) or res.get("success") is not True:
            msg = ""
            if isinstance(res, dict):
                msg = str(res.get("message") or res.get("code") or "")
            msg = msg or f"HTTP {status2}"
            return {"ok": False, "claimed": False, "status": state, "amount": amount,
                    "business_date": business_date, "error": friendly_claim_error(msg),
                    "quota": quota}
        card2 = (((res.get("data") or {}).get("dailyCheckIn")
                  if isinstance(res.get("data"), dict) else {}) or {})
        if not isinstance(card2, dict):
            card2 = {}
        return {
            "ok": True,
            "claimed": card2.get("status") == "claimed",
            "status": str(card2.get("status") or ""),
            "amount": int(card2.get("amount") or amount),
            "business_date": str(card2.get("businessDate") or today),
            "error": "",
            "quota": quota,
        }

    # ------------------------------------------------- newbie onboarding
    def post_register(self, account: "object") -> Dict[str, Any]:
        """Claim the 8 newbie tasks (10 000 points) — best effort, never raises."""
        token = str(getattr(account, "token", "") or "")
        headers = self.auth_headers(account)
        claimed: List[str] = []
        failed: List[str] = []
        points = 0
        try:
            status, _h, state = net.request_json(
                "GET", self._base() + "/onboarding/tasks", headers=headers, timeout=20)
            tasks: Dict[str, Any] = {}
            if status == 200 and isinstance(state, dict):
                data = state.get("data") if isinstance(state.get("data"), dict) else state
                tasks = dict((data or {}).get("tasks") or {})
            for key, value in TASK_POINTS.items():
                if tasks.get(key) is True:
                    continue
                try:
                    code, _h2, res = net.request_json(
                        "POST", self._base() + "/onboarding/tasks/complete",
                        headers=headers, body={"key": key}, timeout=20)
                except Exception:                           # noqa: BLE001
                    failed.append(key)
                    continue
                if code == 200 and isinstance(res, dict):
                    body_code = str(res.get("code") or res.get("errorCode") or "")
                    if not body_code or body_code == "000000":
                        claimed.append(key)
                        points += value
                        continue
                    if body_code == "100002":               # session dead: stop
                        failed.append(key)
                        break
                failed.append(key)
        except Exception:                                   # noqa: BLE001
            pass
        return {"claimed": claimed, "failed": failed, "claimed_points": points}


def _quota_from_summary(data: Dict[str, Any]) -> Dict[str, Any]:
    permanent, daily = data.get("permanent"), data.get("daily")
    available = None
    if isinstance(permanent, (int, float)) and isinstance(daily, (int, float)):
        available = int(permanent) + int(daily)
    return {
        "balance": int(permanent) if isinstance(permanent, (int, float)) else None,
        "daily_balance": int(daily) if isinstance(daily, (int, float)) else None,
        "available": available,
    }
