"""Tiny HTTP helpers built on urllib — no third-party packages."""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from typing import Any, Dict, Optional, Tuple


class NetworkError(RuntimeError):
    """Transport-level failure (DNS, refused, timeout)."""


def request(method: str, url: str, *, headers: Optional[Dict[str, str]] = None,
            body: Any = None, timeout: float = 30.0) -> Tuple[int, Dict[str, str], bytes]:
    """Send one HTTP request and return ``(status, headers, raw_body)``.

    HTTP error statuses are returned, not raised — callers decide what a
    401/402/429 means.
    """
    data = None
    hdrs = dict(headers or {})
    if body is not None:
        if isinstance(body, (dict, list)):
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            hdrs.setdefault("Content-Type", "application/json")
        elif isinstance(body, str):
            data = body.encode("utf-8")
        else:
            data = body
    req = urllib.request.Request(url, data=data, method=method.upper(), headers=hdrs)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, {k.lower(): v for k, v in resp.headers.items()}, resp.read()
    except urllib.error.HTTPError as exc:
        raw = b""
        try:
            raw = exc.read()
        except Exception:                               # noqa: BLE001
            pass
        headers_out = {k.lower(): v for k, v in (exc.headers.items() if exc.headers else [])}
        return exc.code, headers_out, raw
    except Exception as exc:                            # noqa: BLE001
        raise NetworkError(f"{method.upper()} {url} 失败：{exc}") from exc


def request_json(method: str, url: str, **kwargs: Any) -> Tuple[int, Dict[str, str], Any]:
    status, headers, raw = request(method, url, **kwargs)
    try:
        parsed = json.loads(raw.decode("utf-8")) if raw else None
    except Exception:                                   # noqa: BLE001
        parsed = None
    return status, headers, parsed
