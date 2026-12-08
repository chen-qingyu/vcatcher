"""Shared bandwidth limiting for concurrent downloads.

A single token bucket per task is shared by all worker threads, so the limit
applies to the task as a whole rather than to each connection.
"""

import threading
import time


class RateLimiter:
    """Token bucket in bytes/second; ``kbps <= 0`` disables limiting.

    The bucket starts empty so the first read is already paced.
    """

    def __init__(self, kbps: int = 0, *, burst_seconds: float = 0.5) -> None:
        """Create a bucket that paces ``kbps`` kilobytes per second."""
        self.rate = max(0, int(kbps)) * 1024
        self.capacity = max(1.0, self.rate * burst_seconds)
        self._tokens = 0.0
        self._updated = time.monotonic()
        self._lock = threading.Lock()
        self.total_requested = 0

    @property
    def enabled(self) -> bool:
        """Return whether throttling is active."""
        return self.rate > 0

    def acquire(self, nbytes: int) -> None:
        """Block until ``nbytes`` may be transferred."""
        if nbytes <= 0:
            return
        self.total_requested += nbytes
        if not self.enabled:
            return
        # Consume in ≤ one-burst slices so one huge chunk cannot drive the
        # bucket deeply negative and stall the other threads.
        remaining = nbytes
        while remaining > 0:
            step = int(min(remaining, self.capacity))
            self._consume(step)
            remaining -= step

    def _consume(self, amount: int) -> None:
        with self._lock:
            now = time.monotonic()
            self._tokens = min(self.capacity, self._tokens + (now - self._updated) * self.rate)
            self._updated = now
            # A negative balance is repaid by the sleep below.
            self._tokens -= amount
            wait = -self._tokens / self.rate if self._tokens < 0 else 0.0
        if wait > 0:
            time.sleep(wait)
