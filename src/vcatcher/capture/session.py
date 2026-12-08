"""One capture session: proxy sidecar + browser + detector + optional download.

Both ``vcatcher capture`` and the local panel drive the same class so the two
front ends cannot drift apart. Everything Playwright touches stays on the
session thread (the sync API is not thread-safe); the outside world only calls
:meth:`start`, :meth:`stop` and :meth:`snapshot`.
"""

import contextlib
import logging
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from ..config import VIEWPORT, Settings
from ..models import MediaTask
from ..store import Store

logger = logging.getLogger("vcatcher.capture.session")

PROBE_INTERVAL_SECONDS = 2.0
_MAX_EVENTS = 500


@dataclass(slots=True)
class CaptureOptions:
    url: str
    headless: bool | None = None
    channel: str = ""
    seconds: float | None = None
    use_proxy: bool | None = None
    auto_download: bool | None = None
    # False = only open the browser; listening starts on begin_capture().
    start_armed: bool = True


@dataclass(slots=True)
class CaptureEvent:
    """One line of session progress, rendered by the CLI or the panel."""

    kind: str  # info | task | update | auto-start | auto-progress | auto-done | auto-failed
    message: str  # warning | error | done
    task: MediaTask | None = None
    at: float = field(default_factory=time.time)
    data: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "message": self.message,
            "task_id": self.task.id if self.task is not None else "",
            "at": self.at,
            "data": self.data,
        }


@dataclass(slots=True)
class _PageWatcher:
    """One tab: a CDP sniffer plus the next time the page probe should run."""

    page: Any
    sniffer: Any
    next_probe_at: float = 0.0


class CaptureSession:
    """Runs one capture in a background thread and reports what it finds."""

    def __init__(
        self,
        settings: Settings,
        store: Store,
        options: CaptureOptions,
        *,
        on_event: Callable[[CaptureEvent], None] | None = None,
    ) -> None:
        self.settings = settings
        self.store = store
        self.options = options
        self.on_event = on_event
        self.state = "idle"  # idle | running | finished | failed
        self.error = ""
        self.task_ids: list[str] = []
        self.page_titles: dict[str, str] = {}
        self.started_at = 0.0
        self.finished_at: float | None = None
        self._events: deque[CaptureEvent] = deque(maxlen=_MAX_EVENTS)
        # Auto download progress keyed by task id; read by the panel while the
        # capture thread keeps downloading.
        self._auto_progress: dict[str, dict[str, Any]] = {}
        self._stop = threading.Event()
        self._arm = threading.Event()
        self._armed = options.start_armed
        if options.start_armed:
            self._arm.set()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            raise RuntimeError("捕获会话已经在运行")
        self.state = "running"
        self.error = ""
        self.started_at = time.time()
        self.finished_at = None
        self._thread = threading.Thread(target=self._run, name="vcatcher-capture", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        """Ask the loop to wind down; it still finishes in-flight auto downloads."""
        self._stop.set()

    def begin_capture(self) -> bool:
        """Start listening on an already-open browser; False if it cannot."""
        if not self.running:
            return False
        # Visible in the next snapshot immediately; the loop attaches the
        # sniffers on its next tick (Playwright is single-threaded).
        self._armed = True
        self._arm.set()
        return True

    def wait(self, timeout: float | None = None) -> bool:
        """Block until the thread ends (or ``timeout``); True when it did."""
        thread = self._thread
        if thread is None:
            return True
        deadline = None if timeout is None else time.monotonic() + timeout
        try:
            while thread.is_alive():
                if deadline is not None and time.monotonic() >= deadline:
                    return False
                thread.join(0.2)
        except KeyboardInterrupt:
            raise
        return True

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def auto_progress(self) -> dict[str, dict[str, Any]]:
        """Live auto-download progress, keyed by task id."""
        with self._lock:
            return {task_id: dict(value) for task_id, value in self._auto_progress.items()}

    def snapshot(self, *, events: int = 200) -> dict[str, Any]:
        with self._lock:
            recent = [event.to_dict() for event in list(self._events)[-events:]]
            task_ids = list(self.task_ids)
            progress = {task_id: dict(value) for task_id, value in self._auto_progress.items()}
        return {
            "state": self.state,
            "url": self.options.url,
            "error": self.error,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "elapsed": round((self.finished_at or time.time()) - self.started_at, 1)
            if self.started_at
            else 0.0,
            "auto_download": self._auto_enabled(),
            "armed": self._armed,
            "task_ids": task_ids,
            "auto_progress": progress,
            "events": recent,
        }

    def _emit(
        self,
        kind: str,
        message: str,
        task: MediaTask | None = None,
        data: dict[str, Any] | None = None,
    ) -> None:
        event = CaptureEvent(kind=kind, message=message, task=task, data=data or {})
        with self._lock:
            self._events.append(event)
        if self.on_event is not None:
            try:
                self.on_event(event)
            except Exception:  # noqa: BLE001 - rendering must never kill capture
                logger.debug("capture event handler failed", exc_info=True)

    def _run(self) -> None:
        try:
            self._loop()
        except Exception as exc:  # noqa: BLE001 - surface every failure in the UI
            logger.exception("capture session failed")
            self.error = f"{type(exc).__name__}: {exc}"
            self.state = "failed"
            self._emit("error", f"捕获失败：{self.error}")
        finally:
            self.finished_at = time.time()
            if self.state == "running":  # _loop already marks hard failures
                self.state = "finished"
            self._emit("done", f"会话结束，共识别 {len(self.task_ids)} 个任务")

    def _loop(self) -> None:
        from playwright.sync_api import Error as PlaywrightError

        from ..download.auto import DEFAULT_SETTLE_SECONDS, AutoDownloader, AutoEvent
        from .browser import BrowserLaunchError, BrowserOptions, open_browser
        from .cdp import NetworkSniffer
        from .detector import MediaDetector, summarize_task
        from .injector import install as install_probe
        from .injector import read_snapshot
        from .proxy import MitmProxy, ProxyError, ProxyEventTail, to_observation

        settings = self.settings
        options = self.options
        use_proxy = settings.capture.proxy.enabled if options.use_proxy is None else options.use_proxy

        proxy_session: MitmProxy | None = None
        proxy_tail: ProxyEventTail | None = None
        if use_proxy:
            try:
                proxy_session = MitmProxy(settings)
                proxy_tail = ProxyEventTail(proxy_session.start())
            except ProxyError as exc:
                if proxy_session is not None:
                    proxy_session.stop()
                proxy_session = None
                if options.use_proxy is True:  # explicitly requested -> hard failure
                    raise
                self._emit(
                    "warning",
                    f"代理抓包已跳过：{exc}。继续使用 CDP + 页面探针捕获。",
                )

        if proxy_session is not None:
            # Downloads must follow the upstream that actually answered.
            settings.capture.proxy.upstream = proxy_session.upstream

        browser = BrowserOptions(
            profile_dir=settings.profile_dir,
            headless=settings.capture.headless if options.headless is None else options.headless,
            channel=options.channel or settings.capture.channel,
            width=VIEWPORT[0],
            height=VIEWPORT[1],
            proxy_url=proxy_session.proxy_url if proxy_session else "",
            # mitmproxy re-signs TLS, so the capture profile must not verify it.
            ignore_https_errors=True,
        )
        listen = options.seconds if options.seconds is not None else settings.capture.listen_seconds

        reported: set[str] = set()

        def on_new(task: MediaTask) -> None:
            reported.add(task.id)
            if task.id not in self.task_ids:
                self.task_ids.append(task.id)
            if task.source == "mse" and not task.extra.get("downloadable", True):
                self._emit(
                    "task",
                    f"{task.id} {summarize_task(task)}（临时记录：页面未暴露清单，稍后若识别到会自动合并）",
                    task,
                )
            else:
                self._emit("task", f"{task.id} {summarize_task(task)}  {task.url}", task)
            if auto is not None:
                auto.offer(task)

        def on_update(task: MediaTask) -> None:
            if task.id not in self.task_ids:
                self.task_ids.append(task.id)
                self._emit("task", f"{task.id} {summarize_task(task)}", task)
            elif task.id not in reported and task.segment_count:
                reported.add(task.id)
                self._emit(
                    "update",
                    f"{task.id} 已解析 {task.segment_count} 个分片"
                    + (f"（{task.duration_seconds:.1f}s）" if task.duration_seconds else ""),
                    task,
                )
            if auto is not None:
                auto.offer(task)

        detector = MediaDetector(self.store, settings, on_new=on_new, on_update=on_update)
        auto: AutoDownloader | None = None
        if self._auto_enabled():

            def on_auto(event: AutoEvent) -> None:
                mapping = {
                    "started": ("auto-start", f"自动下载 {event.task.id} {summarize_task(event.task)}"),
                    "progress": ("auto-progress", f"自动下载 {event.task.id}：{event.message}"),
                    "finished": ("auto-done", f"自动下载完成 {event.output}"),
                    "failed": ("auto-failed", f"自动下载失败：{event.message}"),
                    "skipped": ("auto-skipped", f"跳过自动下载 {event.task.id}：{event.message}"),
                }
                kind, message = mapping.get(event.kind, ("info", event.message))
                data: dict[str, Any] = {}
                with self._lock:
                    if event.kind == "started":
                        self._auto_progress[event.task.id] = {
                            "task_id": event.task.id,
                            "status": "running",
                            "message": "下载中",
                            "completed": 0,
                            "total": event.task.segment_count,
                            "bytes_done": 0,
                            "bytes_total": None,
                        }
                    elif event.kind == "progress":
                        data = {
                            "task_id": event.task.id,
                            "status": "running",
                            "message": event.message,
                            "completed": event.completed,
                            "total": event.total,
                            "bytes_done": event.bytes_done,
                            "bytes_total": event.bytes_total,
                        }
                        self._auto_progress[event.task.id] = data
                    elif event.kind == "finished":
                        self._auto_progress.pop(event.task.id, None)
                    elif event.kind == "failed":
                        self._auto_progress[event.task.id] = {
                            "task_id": event.task.id,
                            "status": "failed",
                            "message": event.message,
                            "completed": 0,
                            "total": 0,
                            "bytes_done": 0,
                            "bytes_total": None,
                        }
                self._emit(kind, message, event.task, data)

            auto = AutoDownloader(
                self.store,
                settings,
                min_seconds=settings.capture.auto_download_min_seconds,
                min_size_mb=settings.capture.auto_download_min_size_mb,
                on_event=on_auto,
            )

        watchers: list[_PageWatcher] = []
        try:
            with open_browser(browser) as (context, page):
                self._emit(
                    "info",
                    f"浏览器已启动 channel={browser.channel} headless={browser.headless}",
                )
                if proxy_session is not None:
                    chain = proxy_session.upstream or "直连（未检测到 Clash）"
                    self._emit(
                        "info",
                        f"代理链已启用：浏览器 → {proxy_session.proxy_url} → {chain}",
                    )
                if auto is not None:
                    self._emit(
                        "info",
                        f"自动下载已开启（静默窗口 {DEFAULT_SETTLE_SECONDS:g} 秒）",
                    )

                try:
                    install_probe(context)
                except PlaywrightError as exc:
                    self._emit("warning", f"页面探针注入失败（仅影响 MSE/DRM 识别）：{exc}")

                def watch(target: Any) -> None:
                    if not self._armed:
                        return  # nothing is recorded before "开始捕获"
                    if any(watcher.page is target for watcher in watchers):
                        return
                    sniffer = NetworkSniffer()
                    try:
                        sniffer.attach(context, target)
                    except PlaywrightError:
                        return
                    watchers.append(_PageWatcher(page=target, sniffer=sniffer))

                context.on("page", watch)
                if self._armed:
                    watch(page)

                try:
                    page.goto(options.url, wait_until="domcontentloaded")
                except PlaywrightError as exc:
                    self._emit("warning", f"打开页面失败：{exc}（浏览器仍然打开，可手动输入网址）")

                def sync_watcher_meta() -> None:
                    for watcher in watchers:
                        try:
                            watcher.sniffer.current_page_url = watcher.page.url
                        except PlaywrightError:
                            continue  # the tab closed between checks
                        with contextlib.suppress(PlaywrightError):
                            watcher.sniffer.current_title = watcher.page.title()

                sync_watcher_meta()

                if not self._armed:
                    self._emit(
                        "info",
                        "浏览器已打开，但还没有开始识别：先登录 / 找到视频页，"
                        "再点「开始捕获」。",
                    )
                else:
                    self._emit("info", "请在页面中播放视频，识别结果会实时显示。")

                deadline: float | None = (
                    time.monotonic() + max(5.0, listen) if self._armed else None
                )
                capturing = self._armed
                timed_out = True
                while not self._stop.is_set():
                    if not capturing and self._arm.is_set():
                        capturing = True
                        deadline = time.monotonic() + max(5.0, listen)
                        for target in context.pages:
                            watch(target)
                        sync_watcher_meta()
                        self._emit(
                            "info",
                            "已开始识别。若视频已经在播，建议刷新页面再播一次，"
                            "否则可能漏掉播放列表请求。",
                        )
                    if deadline is not None and time.monotonic() >= deadline:
                        break

                    alive = False
                    now = time.monotonic()
                    if not capturing:
                        for target in context.pages:
                            try:
                                if not target.is_closed():
                                    alive = True
                                    break
                            except PlaywrightError:
                                continue
                    for watcher in watchers:
                        target = watcher.page
                        try:
                            if target.is_closed():
                                continue
                        except PlaywrightError:
                            continue
                        alive = True
                        if not capturing:
                            continue
                        sniffer = watcher.sniffer
                        try:
                            sniffer.current_page_url = target.url
                        except PlaywrightError:
                            continue
                        with contextlib.suppress(PlaywrightError):
                            sniffer.current_title = target.title()
                        if sniffer.current_title and sniffer.current_page_url:
                            self.page_titles[sniffer.current_page_url] = sniffer.current_title
                        for observation in sniffer.drain():
                            detector.handle(observation)
                        if now >= watcher.next_probe_at:
                            watcher.next_probe_at = now + PROBE_INTERVAL_SECONDS
                            snapshot = read_snapshot(target)
                            if snapshot is not None:
                                detector.ingest_probe(
                                    snapshot, sniffer.current_page_url, sniffer.current_title
                                )

                    # Proxy events arrive out of band; give them page context.
                    if proxy_tail is not None and capturing:
                        for watcher in watchers:
                            try:
                                if watcher.page.is_closed():
                                    continue
                                detector.current_page_url = watcher.page.url
                            except PlaywrightError:
                                continue
                            with contextlib.suppress(PlaywrightError):
                                detector.current_title = watcher.page.title()
                            break
                        for event in proxy_tail.poll():
                            observation = to_observation(event)
                            if observation is not None:
                                detector.handle(observation)
                    if auto is not None:
                        auto.tick()
                    if not alive:
                        self._emit("info", "浏览器窗口已全部关闭。")
                        timed_out = False
                        break
                    try:
                        page.wait_for_timeout(300)
                    except PlaywrightError:
                        time.sleep(0.3)
                if timed_out:
                    if self._stop.is_set():
                        self._emit("info", "已手动停止监听。")
                    else:
                        self._emit("info", "监听时间到，已停止。")
        except BrowserLaunchError as exc:
            self.error = str(exc)
            self.state = "failed"
            self._emit("error", f"浏览器无法启动：{exc}")
        finally:
            if proxy_session is not None:
                proxy_session.stop()
            if auto is not None:
                if auto.active:
                    self._emit("info", "等待自动下载完成…（已下载的分片可续传）")
                remaining = auto.finish()
                if remaining:
                    self._emit("warning", f"{remaining} 个自动下载未完成，可稍后单独下载")

    def _auto_enabled(self) -> bool:
        if self.options.auto_download is not None:
            return self.options.auto_download
        return self.settings.capture.auto_download
