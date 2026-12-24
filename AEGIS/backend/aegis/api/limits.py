"""A small rate limit in memory. It is enough for one API process."""

from __future__ import annotations

import time
from threading import Lock

from aegis.errors import TooManyRequestsError

MAX_KEYS = 10_000


class RateLimit:
    def __init__(self, count: int, seconds: float) -> None:
        self._count, self._seconds = count, seconds
        self._seen: dict[str, tuple[float, int]] = {}
        self._lock = Lock()

    def allows(self, key: str) -> bool:
        """Count one request. Return False when the limit is reached."""
        now = time.monotonic()
        with self._lock:
            start, used = self._seen.get(key, (now, 0))
            if now - start >= self._seconds:
                start, used = now, 0
            if used >= self._count:
                return False
            if key not in self._seen and len(self._seen) >= MAX_KEYS:
                self._clean(now)
            self._seen[key] = (start, used + 1)
            return True

    def check(self, key: str) -> None:
        if not self.allows(key):
            raise TooManyRequestsError("Too many requests. Wait a moment and try again.")

    def _clean(self, now: float) -> None:
        self._seen = {k: v for k, v in self._seen.items() if now - v[0] < self._seconds}
        while len(self._seen) >= MAX_KEYS:
            self._seen.pop(next(iter(self._seen)))
