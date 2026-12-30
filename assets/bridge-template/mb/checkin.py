"""Daily reward helper shared by the gateway keeper and the console.

Design rules (learned the hard way):
* the A-end may say "available" yet reject the claim (e.g. Loomy's
  FREE_REWARD_REJECTED). That is a normal business answer, not a bug:
  remember the reason, show it in the console, and **do not hammer** the
  reward endpoint — automatic retries are throttled by
  ``checkin_retry_seconds`` (default 30 min), a manual click retries once.
* persist status / date / amount / error / tried_at on the account so the
  throttle survives restarts and page reloads.
"""

from __future__ import annotations

import datetime
import time
from typing import Any, Dict


def business_date_now() -> str:
    """Business day in Asia/Shanghai (the day the platform's reward resets)."""
    tz = datetime.timezone(datetime.timedelta(hours=8))
    return datetime.datetime.now(tz).strftime("%Y-%m-%d")


def run_checkin(provider: Any, account: Any, cfg: Dict[str, Any],
                *, force: bool = False) -> Dict[str, Any]:
    """Ask the provider to claim today's reward, with throttling + persistence."""
    today = business_date_now()
    retry_seconds = float(cfg.get("checkin_retry_seconds") or 1800)
    if (not force and account.daily_checkin_status == "claimed"
            and account.daily_checkin_date == today):
        return {"ok": True, "claimed": True, "status": "claimed",
                "amount": account.daily_checkin_amount, "error": "", "throttled": True}
    recent_fail = (bool(account.daily_checkin_error)
                   and (time.time() - float(account.daily_checkin_tried_at or 0.0)) < retry_seconds)
    if recent_fail and not force:
        return {"ok": False, "claimed": False, "status": account.daily_checkin_status,
                "amount": account.daily_checkin_amount,
                "error": account.daily_checkin_error, "throttled": True}

    account.daily_checkin_tried_at = time.time()
    try:
        result = provider.checkin(account) or {}
    except Exception as exc:                            # noqa: BLE001
        result = {"ok": False, "error": str(exc)}
    claimed = bool(result.get("claimed"))
    status = str(result.get("status") or account.daily_checkin_status or "")
    error = "" if claimed or result.get("ok") else str(result.get("error") or "")
    amount = int(result.get("amount") or account.daily_checkin_amount or 0)

    account.daily_checkin_status = status
    if claimed or result.get("business_date"):
        account.daily_checkin_date = str(result.get("business_date") or today)
    elif not account.daily_checkin_date:
        account.daily_checkin_date = today
    account.daily_checkin_amount = amount
    account.daily_checkin_error = error
    out = {"ok": bool(result.get("ok")) or claimed, "claimed": claimed,
           "status": status, "amount": amount, "error": error, "throttled": False}
    if result.get("quota") is not None:
        account.quota = result["quota"]
        account.quota_updated_at = time.time()
        out["quota"] = result["quota"]
    return out
