"""Anti-risk-control guards: local pacing so one account is never hammered.

These limits protect the user's own account from looking like a bot. All of
them are configurable in ``config.json`` → ``guard``; 0 disables a limit.
"""

from __future__ import annotations

import random
import threading
import time
from typing import Any, Dict, List


class GuardError(RuntimeError):
    def __init__(self, message: str, retry_after: float = 0.0):
        super().__init__(message)
        self.retry_after = float(retry_after or 0.0)


class RateGuard:
    def __init__(self, cfg: Dict[str, Any]):
        guard = cfg.get("guard") or {}
        self.max_concurrent = int(guard.get("max_concurrent") or 2)
        self.min_interval = float(guard.get("min_interval_seconds") or 0.0)
        self.max_rpm = int(guard.get("max_requests_per_minute") or 0)
        self.max_wait = float(guard.get("max_queue_wait_seconds") or 30.0)
        self.cooldown = float(guard.get("rate_limit_cooldown_seconds") or 10.0)
        self._lock = threading.Lock()
        self._active = 0
        self._times: List[float] = []
        self._snooze_until = 0.0
        self._strikes = 0

    # ----------------------------------------------------------- pacing
    def acquire(self) -> None:
        """Block until a request may start; raise GuardError when queueing
        would exceed ``max_queue_wait_seconds``."""
        deadline = time.time() + max(0.0, self.max_wait)
        while True:
            wait = 0.0
            with self._lock:
                now = time.time()
                if now < self._snooze_until:
                    wait = self._snooze_until - now
                elif self._active >= self.max_concurrent:
                    wait = 0.05
                else:
                    if self.min_interval > 0 and self._times:
                        gap = self.min_interval - (now - self._times[-1])
                        if gap > 0:
                            wait = gap
                    if wait <= 0 and self.max_rpm > 0:
                        self._times = [t for t in self._times if now - t < 60.0]
                        if len(self._times) >= self.max_rpm:
                            wait = 60.0 - (now - self._times[0])
                    if wait <= 0:
                        self._active += 1
                        self._times.append(now)
                        if len(self._times) > 500:
                            self._times = self._times[-500:]
                        return
                if now + wait > deadline:
                    raise GuardError("本地排队等待超时（防风控节流）", retry_after=max(wait, 1.0))
            time.sleep(min(max(wait, 0.05), 0.25))

    def release(self) -> None:
        with self._lock:
            self._active = max(0, self._active - 1)

    # ------------------------------------------------------- 429 backoff
    def note_rate_limited(self, retry_after: float = 0.0) -> float:
        """Short, polite backoff after an upstream 429. Returns the delay."""
        with self._lock:
            base = retry_after if retry_after and retry_after > 0 else self.cooldown * (2 ** self._strikes)
            delay = min(float(base), 120.0) * random.uniform(0.85, 1.15)
            self._strikes += 1
            self._snooze_until = time.time() + delay
            return delay

    def note_success(self) -> None:
        with self._lock:
            self._strikes = 0

    def snooze_left(self) -> float:
        with self._lock:
            return max(0.0, self._snooze_until - time.time())
