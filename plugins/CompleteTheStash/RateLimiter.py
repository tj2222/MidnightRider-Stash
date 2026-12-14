"""Thread-safe sliding-window rate limiter for API requests."""

from __future__ import annotations

import threading
import time
from collections import deque
from collections.abc import Callable

from constants import STASHDB_MAX_REQUESTS_PER_MINUTE, STASHDB_RATE_LIMIT_WINDOW_SECONDS


class SlidingWindowRateLimiter:
    """Enforces at most `max_requests` within any rolling `window_seconds` window."""

    def __init__(
        self,
        max_requests: int = STASHDB_MAX_REQUESTS_PER_MINUTE,
        window_seconds: float = STASHDB_RATE_LIMIT_WINDOW_SECONDS,
        clock: Callable[[], float] = time.monotonic,
        sleeper: Callable[[float], None] = time.sleep,
        on_wait: Callable[[float], None] | None = None,
    ) -> None:
        self.max_requests = max_requests
        self.window_seconds = window_seconds
        self._clock = clock
        self._sleeper = sleeper
        self._on_wait = on_wait
        self._timestamps: deque[float] = deque()
        self._lock = threading.Lock()

    def acquire(self) -> None:
        """Block until a request slot is available inside the sliding window."""
        if self.max_requests <= 0 or self.window_seconds <= 0:
            return

        while True:
            with self._lock:
                now = self._clock()
                cutoff = now - self.window_seconds
                while self._timestamps and self._timestamps[0] <= cutoff:
                    self._timestamps.popleft()

                if len(self._timestamps) < self.max_requests:
                    self._timestamps.append(now)
                    return

                wait_time = (self._timestamps[0] + self.window_seconds) - now

            if wait_time > 0:
                if self._on_wait is not None:
                    self._on_wait(wait_time)
                self._sleeper(wait_time)
