"""Config load/save — plain JSON, stdlib only.

Every key has a default in ``DEFAULTS``; ``config.json`` only overrides what
the user (or the scaffold script) chose to change.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any, Dict, Optional

ROOT = Path(__file__).resolve().parent.parent

DEFAULTS: Dict[str, Any] = {
    # --- identity of this bridge -------------------------------------
    "platform": "generic",          # A-end slug, e.g. loomy / trae / qwen
    "platform_label": "模型平台",    # human label shown in the console

    # --- listening addresses (loopback only by default) --------------
    "host": "127.0.0.1",
    "port": 17890,                  # OpenAI-compatible gateway
    "console_port": 17891,          # local setup console

    # --- optional client auth for the gateway ------------------------
    # empty = no key needed (localhost only). Set any string to require
    # "Authorization: Bearer <key>" or "x-api-key: <key>" from the B-end.
    "gateway_api_key": "",

    # --- A-end (upstream) description --------------------------------
    "upstream": {
        "base_url": "",             # e.g. https://api.example.com/v1
        "auth": "bearer",           # bearer | header | none
        "auth_header": "Authorization",
        "auth_prefix": "Bearer ",
        "extra_headers": {},        # static headers the A-end expects
        "identity_header": "",      # optional header that carries device_id
        "models_path": "/models",   # relative to base_url, or absolute
        "chat_path": "/chat/completions",
    },

    # --- anti-risk-control guards (0 disables a limit) ---------------
    "guard": {
        "max_concurrent": 2,                    # in-flight requests
        "min_interval_seconds": 0.4,            # gap between requests
        "max_requests_per_minute": 30,          # rolling 60s cap
        "max_queue_wait_seconds": 30,           # max time a request may queue
        "rate_limit_cooldown_seconds": 10,      # base backoff after HTTP 429
    },

    "timeout": 600.0,               # upstream read timeout (seconds)
    "log_dir": "logs",
    "log_requests": True,
    "session_ttl_days": 14,         # 0 = unknown / no expiry tracking

    # --- multi-account routing (the user's own accounts only) ---------
    "strategy": "balance",          # balance | round_robin | lru
    "quota_cooldown_seconds": 300,  # pause an account this long after HTTP 402

    # --- optional daily reward (only when the A-end supports it) ------
    "auto_checkin": False,          # gateway keeper claims once a day
    "checkin_retry_seconds": 1800,  # do not retry a rejected claim for 30 min
}


def _merge(base: Dict[str, Any], extra: Dict[str, Any]) -> Dict[str, Any]:
    out = copy.deepcopy(base)
    for key, value in (extra or {}).items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _merge(out[key], value)
        else:
            out[key] = value
    return out


def config_path(root: Optional[Path] = None) -> Path:
    return (Path(root) if root else ROOT) / "config.json"


def load_config(root: Optional[Path] = None) -> Dict[str, Any]:
    path = config_path(root)
    raw: Any = {}
    if path.exists():
        try:
            raw = json.loads(path.read_text(encoding="utf-8") or "{}")
        except Exception:
            raw = {}
    return _merge(DEFAULTS, raw if isinstance(raw, dict) else {})


def update_config(patch: Dict[str, Any], root: Optional[Path] = None) -> Dict[str, Any]:
    """Merge ``patch`` into config.json (keeps keys the user added by hand)."""
    path = config_path(root)
    raw: Any = {}
    if path.exists():
        try:
            raw = json.loads(path.read_text(encoding="utf-8") or "{}")
        except Exception:
            raw = {}
    if not isinstance(raw, dict):
        raw = {}
    raw.update(patch or {})
    path.write_text(json.dumps(raw, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return load_config(root)
