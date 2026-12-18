"""Process-local bounded scheduler shared by panel jobs and auto downloads."""

import logging
import threading
from collections import deque
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable

    from ..config import Settings

logger = logging.getLogger("vcatcher.scheduler")
_SCHEDULERS_LOCK = threading.Lock()


@dataclass(eq=False, slots=True)
class ScheduledTask:
    """One queued unit of work and its lifecycle callbacks."""

    fn: Callable[[], None]
    name: str
    on_start: Callable[[], None] | None = None
    on_error: Callable[[Exception], None] | None = None
    started: bool = False
    error: Exception | None = None


class DownloadScheduler:
    """Start at most ``settings.download.concurrency`` different tasks.

    Queued work consumes no thread; a worker is created only when a slot is
    available. The limit is read on every dispatch so changing the setting
    affects newly started tasks without rebuilding the scheduler.
    """

    def __init__(self, limit_getter: Callable[[], int]) -> None:
        """Create an idle scheduler whose limit is read dynamically."""
        self._limit_getter = limit_getter
        self._lock = threading.Lock()
        self._queue: deque[ScheduledTask] = deque()
        self._active = 0

    def submit(
        self,
        fn: Callable[[], None],
        *,
        name: str,
        on_start: Callable[[], None] | None = None,
        on_error: Callable[[Exception], None] | None = None,
    ) -> ScheduledTask:
        """Queue work and start it synchronously if a slot is free."""
        entry = ScheduledTask(fn, name, on_start=on_start, on_error=on_error)
        with self._lock:
            self._queue.append(entry)
            self._dispatch_locked()
        return entry

    @property
    def queued_count(self) -> int:
        """Return how many tasks are waiting for a slot."""
        with self._lock:
            return len(self._queue)

    @property
    def active_count(self) -> int:
        """Return how many task worker threads are currently running."""
        with self._lock:
            return self._active

    def _dispatch_locked(self) -> None:
        limit = max(1, int(self._limit_getter()))
        while self._queue and self._active < limit:
            entry = self._queue.popleft()
            try:
                if entry.on_start is not None:
                    entry.on_start()
                worker = threading.Thread(
                    target=self._run_entry,
                    args=(entry,),
                    name=f"vcatcher-download-{entry.name}",
                    daemon=True,
                )
                worker.start()
            except Exception as exc:  # noqa: BLE001 - a failed start is job state, not a crash
                entry.error = exc
                self._report_error(entry, exc)
                continue
            entry.started = True
            self._active += 1

    @staticmethod
    def _report_error(entry: ScheduledTask, exc: Exception) -> None:
        logger.warning("cannot start download task %s: %s", entry.name, exc)
        if entry.on_error is None:
            return
        try:
            entry.on_error(exc)
        except Exception:
            logger.exception("scheduler error callback failed for %s", entry.name)

    def _run_entry(self, entry: ScheduledTask) -> None:
        try:
            entry.fn()
        except BaseException:
            logger.exception("scheduled download task crashed: %s", entry.name)
        finally:
            with self._lock:
                self._active = max(0, self._active - 1)
                self._dispatch_locked()


def get_scheduler(settings: Settings) -> DownloadScheduler:
    """Return the scheduler shared by every caller holding ``settings``."""
    existing = settings.__dict__.get("_download_scheduler")
    if isinstance(existing, DownloadScheduler):
        return existing
    with _SCHEDULERS_LOCK:
        existing = settings.__dict__.get("_download_scheduler")
        if isinstance(existing, DownloadScheduler):
            return existing
        scheduler = DownloadScheduler(lambda: settings.download.concurrency)
        settings.__dict__["_download_scheduler"] = scheduler
        return scheduler
