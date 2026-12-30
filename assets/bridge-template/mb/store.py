"""Local account store — the user's OWN upstream account(s), one bridge = one A-end.

Secrets only ever live in ``accounts.json`` next to ``config.json`` (mode 0600).
Nothing here is uploaded anywhere; only the gateway sends a token, and only to
the A-end described in config.json.

Multiple accounts of the same platform are allowed (the user's own accounts):
the gateway picks one per request (``strategy``: balance | round_robin | lru,
or a manually pinned ``active`` account), skips accounts that are cooling down
or whose login state failed, and each account keeps its own device identity.
"""

from __future__ import annotations

import json
import os
import secrets
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Set


@dataclass
class Account:
    name: str = "default"           # unique id inside this bridge
    token: str = ""
    label: str = ""                 # optional: phone mask / nickname
    obtained_at: int = 0
    expire_at: int = 0
    identity: Dict[str, Any] = field(default_factory=dict)
    quota: Dict[str, Any] = field(default_factory=dict)
    quota_updated_at: int = 0
    last_error: str = ""
    # health / runtime
    auth_failed: bool = False       # 401/403: skip until credential re-entered
    cooldown_until: float = 0.0     # 402 quota exhausted / manual pause
    rate_limit_until: float = 0.0   # 429 short backoff
    last_used: float = 0.0
    # daily reward state (persisted so the retry throttle survives restarts)
    daily_checkin_status: str = ""
    daily_checkin_date: str = ""
    daily_checkin_amount: int = 0
    daily_checkin_error: str = ""
    daily_checkin_tried_at: float = 0.0

    @property
    def logged_in(self) -> bool:
        return bool(self.token)

    @property
    def expired(self) -> bool:
        return bool(self.expire_at) and self.expire_at <= time.time()

    @property
    def cooling(self) -> bool:
        now = time.time()
        return self.cooldown_until > now or self.rate_limit_until > now

    def to_dict(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "token": self.token,
            "label": self.label,
            "obtained_at": self.obtained_at,
            "expire_at": self.expire_at,
            "identity": self.identity,
            "quota": self.quota,
            "quota_updated_at": self.quota_updated_at,
            "last_error": self.last_error,
            "auth_failed": self.auth_failed,
            "daily_checkin_status": self.daily_checkin_status,
            "daily_checkin_date": self.daily_checkin_date,
            "daily_checkin_amount": self.daily_checkin_amount,
            "daily_checkin_error": self.daily_checkin_error,
            "daily_checkin_tried_at": self.daily_checkin_tried_at,
        }

    @classmethod
    def from_dict(cls, raw: Dict[str, Any]) -> "Account":
        return cls(
            name=str(raw.get("name") or raw.get("label") or "default"),
            token=str(raw.get("token") or ""),
            label=str(raw.get("label") or ""),
            obtained_at=int(raw.get("obtained_at") or 0),
            expire_at=int(raw.get("expire_at") or 0),
            identity=dict(raw.get("identity") or {}),
            quota=dict(raw.get("quota") or {}),
            quota_updated_at=int(raw.get("quota_updated_at") or 0),
            last_error=str(raw.get("last_error") or ""),
            auth_failed=bool(raw.get("auth_failed")),
            daily_checkin_status=str(raw.get("daily_checkin_status") or ""),
            daily_checkin_date=str(raw.get("daily_checkin_date") or ""),
            daily_checkin_amount=int(raw.get("daily_checkin_amount") or 0),
            daily_checkin_error=str(raw.get("daily_checkin_error") or ""),
            daily_checkin_tried_at=float(raw.get("daily_checkin_tried_at") or 0.0),
        )

    def public(self) -> Dict[str, Any]:
        """View for the console/status endpoints — never exposes the token."""
        token = self.token or ""
        tail = token[-4:] if len(token) > 8 else ""
        now = time.time()
        return {
            "name": self.name,
            "label": self.label,
            "logged_in": self.logged_in,
            "expired": self.expired,
            "auth_failed": self.auth_failed,
            "cooling_seconds": round(max(self.cooldown_until, self.rate_limit_until) - now, 1)
            if self.cooling else 0,
            "token_hint": ("…" + tail) if tail else "",
            "obtained_at": self.obtained_at,
            "expire_at": self.expire_at,
            "expires_in_days": round((self.expire_at - now) / 86400, 1) if self.expire_at else None,
            "quota": self.quota,
            "quota_updated_at": self.quota_updated_at,
            "last_error": self.last_error,
            "daily_checkin": {
                "status": self.daily_checkin_status,
                "businessDate": self.daily_checkin_date,
                "amount": self.daily_checkin_amount,
                "error": self.daily_checkin_error,
            },
        }


class Store:
    def __init__(self, path: Path, cfg: Dict[str, Any]):
        self.path = Path(path)
        self.cfg = cfg
        self.accounts: List[Account] = []
        self.active: str = ""               # manual pin; "" = auto by strategy
        self.strategy: str = str(cfg.get("strategy") or "balance")
        self._rr = 0
        self._mtime = 0
        self.load()

    # ----------------------------------------------------------- storage
    def _file_mtime(self) -> int:
        try:
            return self.path.stat().st_mtime_ns
        except OSError:
            return 0

    def load(self) -> None:
        if not self.path.exists():
            self._mtime = 0
            return
        self._mtime = self._file_mtime()
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8") or "{}")
        except Exception as exc:                        # noqa: BLE001
            self.accounts = [Account(name="default", last_error=f"accounts.json 解析失败：{exc}")]
            return
        if not isinstance(raw, dict):
            return
        items: List[Any] = []
        if isinstance(raw.get("accounts"), list):
            items = raw["accounts"]
        elif isinstance(raw.get("account"), dict):      # legacy single-account file
            items = [raw["account"]]
        self.accounts = [Account.from_dict(item) for item in items if isinstance(item, dict)]
        self.active = str(raw.get("active") or "")
        if raw.get("strategy"):
            self.strategy = str(raw["strategy"])

    def refresh_if_changed(self) -> bool:
        """Reload from disk when another process (gateway/console) wrote it.

        Gateway and console are separate processes sharing ``accounts.json``;
        each checks the file's mtime before reading or mutating state so a new
        login or a runtime flag set by the other side is seen immediately.
        """
        if self._file_mtime() != self._mtime:
            self.load()
            return True
        return False

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "accounts": [a.to_dict() for a in self.accounts],
            "active": self.active,
            "strategy": self.strategy,
        }
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, self.path)
        self._mtime = self._file_mtime()

    # ---------------------------------------------------------- accessors
    def find(self, name: str) -> Optional[Account]:
        for acc in self.accounts:
            if acc.name == name:
                return acc
        return None

    @property
    def account(self) -> Account:
        """Primary account (manual pin → first logged-in → first).

        Never mutates the list: an empty store yields an ephemeral account so
        callers can inspect ``logged_in`` without creating a phantom row.
        """
        if self.active:
            pinned = self.find(self.active)
            if pinned is not None:
                return pinned
        for acc in self.accounts:
            if acc.token:
                return acc
        if self.accounts:
            return self.accounts[0]
        return Account(name="default")

    def _name_for(self, wanted: str) -> str:
        base = (wanted or "").strip() or "default"
        name, idx = base, 2
        while self.find(name) is not None:
            name = f"{base}-{idx}"
            idx += 1
        return name

    # --------------------------------------------------------- mutations
    def set_token(self, token: str, label: str = "", name: str = "",
                  identity: Optional[Dict[str, Any]] = None) -> Account:
        token = (token or "").strip()
        if not token:
            raise ValueError("凭据不能为空")
        label = (label or "").strip()
        acc: Optional[Account] = None
        if name:
            acc = self.find(name)
        elif label:
            acc = next((a for a in self.accounts if a.name == label or a.label == label), None)
        if acc is None:
            if not self.accounts and not name:
                acc = Account(name=label or "default")
                self.accounts.append(acc)
            else:
                acc = Account(name=self._name_for(name or label))
                self.accounts.append(acc)
        acc.token = token
        if label:
            acc.label = label
        acc.obtained_at = int(time.time())
        ttl_days = float(self.cfg.get("session_ttl_days") or 0)
        acc.expire_at = int(acc.obtained_at + ttl_days * 86400) if ttl_days > 0 else 0
        acc.auth_failed = False
        acc.cooldown_until = 0.0
        acc.rate_limit_until = 0.0
        acc.last_error = ""
        if identity:
            # keep any extra fields the account already had, overlay the new ones
            merged = dict(acc.identity or {})
            merged.update(identity)
            acc.identity = merged
        if not acc.identity:
            # one account = one stable device id, bound on first login
            acc.identity = {"device_id": "mb-" + secrets.token_hex(8),
                            "created_at": int(time.time())}
        self.save()
        return acc

    def remove(self, name: str) -> bool:
        before = len(self.accounts)
        self.accounts = [a for a in self.accounts if a.name != name]
        if self.active == name:
            self.active = ""
        changed = len(self.accounts) != before
        if changed:
            self.save()
        return changed

    def clear(self) -> None:
        self.accounts = []
        self.active = ""
        self.save()

    def set_active(self, name: str) -> None:
        if name and self.find(name) is None:
            raise ValueError("账号不存在：" + name)
        self.active = name or ""
        self.save()

    def set_strategy(self, strategy: str) -> None:
        if strategy not in ("balance", "round_robin", "lru"):
            raise ValueError("策略只支持 balance / round_robin / lru")
        self.strategy = strategy
        self.save()

    # ---------------------------------------------------------- routing
    def pick(self, exclude: Optional[Set[str]] = None) -> Optional[Account]:
        """Pick the next account that may take a request right now."""
        excluded = exclude or set()
        now = time.time()
        cands = [a for a in self.accounts
                 if a.token and not a.auth_failed and not a.expired
                 and not a.cooling and a.name not in excluded]
        if not cands:
            return None
        if self.active:
            pinned = self.find(self.active)
            if pinned in cands:
                return pinned
        if self.strategy == "round_robin":
            chosen = cands[self._rr % len(cands)]
            self._rr += 1
            return chosen
        if self.strategy == "lru":
            return min(cands, key=lambda a: a.last_used or 0)

        def score(acc: Account) -> float:
            value = (acc.quota or {}).get("available")
            return float(value) if isinstance(value, (int, float)) else -1.0
        return max(cands, key=score)

    def wait_seconds(self) -> float:
        """Shortest time until any cooling account becomes usable again."""
        now = time.time()
        waits = [max(a.cooldown_until, a.rate_limit_until) - now
                 for a in self.accounts
                 if a.token and not a.auth_failed and not a.expired and a.cooling]
        return max(1.0, min(waits)) if waits else 0.0
