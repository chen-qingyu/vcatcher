"""Download tasks while capture is still running.

Signed media URLs expire within minutes, so the download starts as soon as a
task is ready: candidates for one page are collected for a short settle window
and only the best one is downloaded, on a background thread.

Only real videos are downloaded automatically — a task must be longer than
``min_seconds`` or bigger than ``min_size``; teasers, ads and thumbnails are
left for the user to pick manually.
"""

import logging
import threading
import time
from collections import deque
from dataclasses import dataclass
from typing import TYPE_CHECKING

from ..models import MediaKind, MediaTask, TaskStatus, human_size
from .pipeline import PipelineError, TaskPipeline
from .scheduler import get_scheduler

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from ..config import Settings
    from ..store import Store
    from .progress import ProgressEvent

logger = logging.getLogger("vcatcher.auto")

DEFAULT_SETTLE_SECONDS = 3.0
DEFAULT_MIN_SECONDS = 60.0
DEFAULT_MIN_SIZE_MB = 3.0
# The panel polls task state once per second, so forward progress at the same
# rate; anything slower makes the bar look stuck on big segments.
PROGRESS_INTERVAL = 1.0
#: Bound the set used to announce rejected tasks once; it is diagnostic only.
_ANNOUNCED_LIMIT = 4096
#: ``resolution`` is ``[width, height]``; only a full pair carries a height.
_RESOLUTION_DIMS = 2


def _qualifies(task: MediaTask, min_seconds: float, min_size_mb: float) -> bool:
    duration = task.effective_duration or 0.0
    size = task.size_bytes or 0
    return duration >= min_seconds or size >= min_size_mb * 1024 * 1024


@dataclass(slots=True)
class AutoEvent:
    """Something the auto downloader did, for the CLI to render."""

    #: started | progress | finished | failed | skipped
    kind: str
    task: MediaTask
    message: str = ""
    output: Path | None = None
    # Filled for "progress" so the panel can draw a real bar.
    completed: int = 0
    total: int = 0
    bytes_done: int = 0
    bytes_total: int | None = None


class AutoDownloader:
    """Collect candidates, pick one per page, download in the background."""

    def __init__(  # noqa: PLR0913 - the three thresholds mirror the config, tests override them
        self,
        store: Store,
        settings: Settings,
        *,
        on_event: Callable[[AutoEvent], None] | None = None,
        settle: float = DEFAULT_SETTLE_SECONDS,
        min_seconds: float = DEFAULT_MIN_SECONDS,
        min_size_mb: float = DEFAULT_MIN_SIZE_MB,
    ) -> None:
        """Create a downloader, taking thresholds from the ``DEFAULT_*`` constants."""
        self.store = store
        self.settings = settings
        self.settle = settle
        self.min_seconds = min_seconds
        self.min_size_mb = min_size_mb
        self.on_event = on_event
        self._lock = threading.Lock()
        self._candidates: dict[str, dict[str, MediaTask]] = {}
        self._deadlines: dict[str, float] = {}
        self._started: set[str] = set()
        self._announced: set[str] = set()
        self._announced_order: deque[str] = deque()
        self._scheduler = get_scheduler(settings)
        self._done_events: list[threading.Event] = []
        self._cancelled = threading.Event()
        self._pipelines: list[TaskPipeline] = []

    def cancel(self) -> None:
        """Ask every in-flight auto download to stop at the next chunk boundary."""
        with self._lock:
            pipelines = list(self._pipelines)
        self._cancelled.set()
        for pipeline in pipelines:
            pipeline.cancel()

    def offer(self, task: MediaTask) -> None:
        """Consider a task the detector just produced (called from capture)."""
        reason, notable = self._reject(task)
        key = _page_key(task)
        event: AutoEvent | None = None
        with self._lock:
            if reason:
                # A task that became ineligible after it was queued (for
                # example a variant leaf superseded and marked SKIPPED) must
                # not remain a stale candidate. DRM is not a rejection reason.
                candidates = self._candidates.get(key)
                if candidates is not None:
                    candidates.pop(task.id, None)
                    if not candidates:
                        self._candidates.pop(key, None)
                        self._deadlines.pop(key, None)
                if notable and task.id not in self._announced:
                    self._announced.add(task.id)
                    self._announced_order.append(task.id)
                    while len(self._announced_order) > _ANNOUNCED_LIMIT:
                        self._announced.discard(self._announced_order.popleft())
                    event = AutoEvent("skipped", task, reason)
            elif key not in self._started:
                self._candidates.setdefault(key, {})[task.id] = task
                self._deadlines[key] = time.monotonic() + self.settle
        if event is not None:
            self._emit(event)

    def tick(self) -> None:
        """Start downloads whose settle window has passed."""
        now = time.monotonic()
        with self._lock:
            due = [
                key
                for key, deadline in self._deadlines.items()
                if deadline <= now and key not in self._started
            ]
        for key in due:
            self._start(key)

    def finish(self, timeout: float | None = None) -> int:
        """Start anything still pending and wait; returns threads left running."""
        with self._lock:
            self._prune_finished_locked()
            pending = [key for key in self._deadlines if key not in self._started]
        for key in pending:
            self._start(key)

        with self._lock:
            events = list(self._done_events)
        deadline = None if timeout is None else time.monotonic() + timeout
        try:
            for event in events:
                while not event.is_set():
                    remaining = None if deadline is None else max(0.0, deadline - time.monotonic())
                    if remaining is not None and remaining <= 0:
                        return sum(1 for item in events if not item.is_set())
                    event.wait(0.2 if remaining is None else min(0.2, remaining))
        except KeyboardInterrupt:
            logger.info("auto download wait interrupted; partial segments stay resumable")
        finally:
            with self._lock:
                self._prune_finished_locked()
        return sum(1 for event in events if not event.is_set())

    @property
    def active(self) -> bool:
        """Return whether any auto download thread is still running."""
        with self._lock:
            self._prune_finished_locked()
            return bool(self._done_events)

    def _prune_finished_locked(self) -> None:
        """Drop completion holders that finished (caller holds the lock)."""
        self._done_events = [event for event in self._done_events if not event.is_set()]

    def _start(self, key: str) -> None:
        with self._lock:
            self._prune_finished_locked()
            if key in self._started:
                return
            candidates = list(self._candidates.pop(key, {}).values())
            self._deadlines.pop(key, None)
            if not candidates:
                return
            best = max(candidates, key=_score)
            self._started.add(key)
            done = threading.Event()
            self._done_events.append(done)

        def run_entry() -> None:
            try:
                if not self._cancelled.is_set():
                    self._run(best)
            finally:
                done.set()

        def on_error(exc: Exception) -> None:
            with self._lock:
                self._started.discard(key)
                if done in self._done_events:
                    self._done_events.remove(done)
                self._candidates.setdefault(key, {})[best.id] = best
                self._deadlines[key] = time.monotonic() + self.settle
            logger.warning("cannot start auto download for %s: %s", best.id, exc)
            self._emit(AutoEvent("failed", best, f"无法启动自动下载线程：{exc}"))

        self._scheduler.submit(
            run_entry,
            name=f"auto-{best.id}",
            on_start=lambda: self._emit(AutoEvent("started", best)),
            on_error=on_error,
        )

    def _run(self, task: MediaTask) -> None:
        last_progress = 0.0
        completed = 0
        total = 0

        def on_progress(event: ProgressEvent) -> None:
            nonlocal last_progress, completed, total
            # Segment downloads also notify per byte; keep the last segment
            # counters so a byte-only tick still reports the real position.
            if event.total:
                completed = event.completed
                total = event.total
            now = time.monotonic()
            if not event.finished and now - last_progress < PROGRESS_INTERVAL:
                return
            last_progress = now
            # A playlist reports per-segment sizes too; only whole-file byte
            # totals are meaningful for the percentage.
            bytes_total = None if task.is_playlist else (event.bytes_total or task.size_bytes)
            self._emit(
                AutoEvent(
                    "progress",
                    task,
                    _progress_message(event, completed, total),
                    completed=completed,
                    total=total,
                    bytes_done=event.bytes_done,
                    bytes_total=bytes_total,
                )
            )

        try:
            # Reload: the capture loop may have merged more segments meanwhile.
            fresh = self.store.get_task(task.id) or task
            pipeline = TaskPipeline(self.store, self.settings, on_progress=on_progress)
            with self._lock:
                self._pipelines.append(pipeline)
            try:
                outcome = pipeline.run(fresh)
            finally:
                with self._lock:
                    if pipeline in self._pipelines:
                        self._pipelines.remove(pipeline)
        except PipelineError as exc:
            self._emit(AutoEvent("failed", task, str(exc)))
        except Exception as exc:
            logger.exception("auto download crashed for %s", task.id)
            self._emit(AutoEvent("failed", task, f"{type(exc).__name__}: {exc}"))
        else:
            self._emit(AutoEvent("finished", outcome.task, "", outcome.output))

    def _reject(self, task: MediaTask) -> tuple[str, bool]:
        """Return ``(reason, notable)``; an empty reason means "download me"."""
        checks = (
            self._reject_status,
            self._reject_source,
            self._reject_availability,
            self._reject_threshold,
        )
        for check in checks:
            reason, notable = check(task)
            if reason:
                return reason, notable
        return "", False

    @staticmethod
    def _reject_status(task: MediaTask) -> tuple[str, bool]:
        """Reject tasks that are not waiting to be downloaded."""
        if task.status not in {TaskStatus.READY, TaskStatus.DISCOVERED}:
            return "状态不是待下载", False
        return "", False

    @staticmethod
    def _reject_source(task: MediaTask) -> tuple[str, bool]:
        """Reject tasks without a direct http(s) media URL."""
        if task.extra.get("downloadable") is False or task.kind is MediaKind.BLOB:
            return "没有可直接下载的地址（MSE/blob）", False
        if not task.url.lower().startswith(("http://", "https://")):
            return "地址不是 http(s)", False
        return "", False

    @staticmethod
    def _reject_availability(task: MediaTask) -> tuple[str, bool]:
        """Reject live/unparsed playlists that cannot be downloaded as fixed files.

        DRM is deliberately *not* checked here. The product policy is to try
        downloading whenever technically possible; the real key/decrypt path
        reports what is unavailable instead of a pre-emptive DRM veto.
        """
        if task.extra.get("live") or _is_live_hls(task):
            return "直播流没有固定分片列表，请手动决定", True
        if task.is_playlist and not task.segments:
            return "播放列表还没有解析出分片", False
        return "", False

    def _reject_threshold(self, task: MediaTask) -> tuple[str, bool]:
        """Reject media below the automatic download duration/size thresholds."""
        if not _qualifies(task, self.min_seconds, self.min_size_mb):
            return (
                (
                    f"时长 {task.effective_duration or 0:.0f}s / 大小 "
                    f"{(task.size_bytes or 0) / 1024 / 1024:.1f} MiB 低于自动下载阈值"
                ),
                False,
            )
        return "", False

    def _emit(self, event: AutoEvent) -> None:
        if self.on_event is None:
            return
        try:
            self.on_event(event)
        except Exception:
            logger.debug("auto download event handler failed", exc_info=True)


def _page_key(task: MediaTask) -> str:
    """Return the page URL that groups a page's candidate tracks."""
    return task.page_url or task.url


def _progress_message(event: ProgressEvent, completed: int, total: int) -> str:
    if total:
        return f"{completed}/{total} 分片"
    if event.bytes_done:
        return f"已下载 {human_size(event.bytes_done)}"
    return "下载中"


def _is_live_hls(task: MediaTask) -> bool:
    hls = task.extra.get("hls")
    return isinstance(hls, dict) and hls.get("end_list") is False


def _score(task: MediaTask) -> tuple[int, int, int, int, int, int]:
    """Rank candidates for the same page; bigger is better."""
    height = 0
    bandwidth = 0
    for variant in task.extra.get("variants") or []:
        if not isinstance(variant, dict):
            continue
        bandwidth = max(bandwidth, int(variant.get("bandwidth") or 0))
        resolution = variant.get("resolution") or []
        if len(resolution) == _RESOLUTION_DIMS:
            height = max(height, int(resolution[1] or 0))
    for rep in task.extra.get("representations") or []:
        if isinstance(rep, dict) and rep.get("kind", "video") == "video":
            height = max(height, int(rep.get("height") or 0))
            bandwidth = max(bandwidth, int(rep.get("bandwidth") or 0))
    return (
        1 if task.is_playlist else 0,
        1 if task.extra.get("audio") else 0,
        height,
        bandwidth,
        task.segment_count,
        task.size_bytes or 0,
    )
