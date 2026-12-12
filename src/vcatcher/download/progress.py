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
        tick: float = 1.0,
    ) -> None:
        """Initialize the tracker with the expected number of segments."""
        self.total = total
        self.bytes_total = bytes_total
        self.label = label
        self.callback = callback
        self.tick = tick
        self._completed = 0
        self._bytes = 0
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._beater: threading.Thread | None = None

    def start(self) -> None:
        """Emit a snapshot every ``tick`` seconds, so big segments still move the bar."""
        if self.tick <= 0 or self._beater is not None:
            return
        self._beater = threading.Thread(target=self._beat, name="vcatcher-progress", daemon=True)
        self._beater.start()

    def close(self) -> None:
        """Stop the heartbeat, if it was started."""
        self._stop.set()
        if self._beater is not None:
            self._beater.join(timeout=2.0)
            self._beater = None

    def _beat(self) -> None:
        while not self._stop.wait(self.tick):
            with self._lock:
                event = self._snapshot(finished=False)
            self._emit(event)

    def add_segment(self, nbytes: int = 0) -> ProgressEvent:
        """Record one finished segment and emit the resulting progress event."""
        with self._lock:
            self._completed += 1
            self._bytes += max(0, nbytes)
            event = self._snapshot(finished=self._completed >= self.total)
        self._emit(event)
        return event

    def _snapshot(self, *, finished: bool) -> ProgressEvent:
        return ProgressEvent(
            completed=self._completed,
            total=self.total,
            bytes_done=self._bytes,
            bytes_total=self.bytes_total,
            label=self.label,
            finished=finished,
        )

    def _emit(self, event: ProgressEvent) -> None:
        if self.callback is not None:
            with contextlib.suppress(Exception):  # UI callbacks must never break downloads
                self.callback(event)
