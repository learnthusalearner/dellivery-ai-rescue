import threading
import time
from collections import deque


class SlidingWindowRateLimiter:
    """Thread-safe sliding-window rate limiter enforcing <= max_requests per window_seconds.

    Also supports global cooldowns triggered by HTTP 429 Retry-After headers.
    """

    def __init__(self, max_requests: int = 28, window_seconds: float = 60.0) -> None:
        if max_requests < 1:
            raise ValueError("max_requests must be >= 1")
        self.max_requests = max_requests
        self.window_seconds = window_seconds
        self._timestamps: deque[float] = deque()
        self._cooldown_until: float = 0.0
        self._lock = threading.Lock()

    def apply_cooldown(self, retry_after_seconds: float) -> None:
        """Pause all requests until now + retry_after_seconds (e.g. from HTTP 429 Retry-After)."""
        if retry_after_seconds <= 0:
            return
        with self._lock:
            target = time.monotonic() + retry_after_seconds
            if target > self._cooldown_until:
                self._cooldown_until = target

    def acquire(self) -> float:
        """Block until a request slot is available. Returns total seconds waited."""
        total_waited = 0.0
        while True:
            with self._lock:
                now = time.monotonic()
                if now < self._cooldown_until:
                    sleep_for = self._cooldown_until - now
                else:
                    cutoff = now - self.window_seconds
                    while self._timestamps and self._timestamps[0] <= cutoff:
                        self._timestamps.popleft()

                    if len(self._timestamps) < self.max_requests:
                        self._timestamps.append(now)
                        return total_waited

                    sleep_for = (self._timestamps[0] + self.window_seconds) - now + 0.02

            if sleep_for > 0:
                time.sleep(sleep_for)
                total_waited += sleep_for

    def current_usage(self) -> int:
        """Return number of requests made in the active sliding window."""
        with self._lock:
            now = time.monotonic()
            cutoff = now - self.window_seconds
            while self._timestamps and self._timestamps[0] <= cutoff:
                self._timestamps.popleft()
            return len(self._timestamps)
