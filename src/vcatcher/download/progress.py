"""Progress reporting shared by file and segment downloads."""

import contextlib
import threading
from collections.abc import Callable
from dataclasses import dataclass


@dataclass(slots=True)
class ProgressEvent:
    """A progress tick. ``total == 0`` means "unknown"."""

    completed: int = 0
    total: int = 0
    bytes_done: int = 0
    bytes_total: int | None = None
    label: str = ""
    finished: bool = False

    @property
    def percent(self) -> float | None:
        """Return the completion percentage, or ``None`` when it is unknown."""
        if self.total > 0:
            return min(100.0, self.completed * 100.0 / self.total)
        if self.bytes_total:
            return min(100.0, self.bytes_done * 100.0 / self.bytes_total)
        return None


ProgressCallback = Callable[[ProgressEvent], None]


class ProgressTracker:
    """Thread-safe accumulator that hands events to an optional callback."""

    def __init__(
        self,
        total: int,
        *,
        bytes_total: int | None = None,
        label: str = "",
        callback: ProgressCallback | None = None,
    ) -> None:
        """Initialize the tracker with the expected number of segments."""
        self.total = total
        self.bytes_total = bytes_total
        self.label = label
        self.callback = callback
        self._completed = 0
        self._bytes = 0
        self._lock = threading.Lock()

    def add_segment(self, nbytes: int = 0) -> ProgressEvent:
        """Record one finished segment and emit the resulting progress event."""
        with self._lock:
            self._completed += 1
            self._bytes += max(0, nbytes)
            return self._event(finished=self._completed >= self.total)

    def _event(self, *, finished: bool) -> ProgressEvent:
        event = ProgressEvent(
            completed=self._completed,
            total=self.total,
            bytes_done=self._bytes,
            bytes_total=self.bytes_total,
            label=self.label,
            finished=finished,
        )
        if self.callback is not None:
            with contextlib.suppress(Exception):  # UI callbacks must never break downloads
                self.callback(event)
        return event
