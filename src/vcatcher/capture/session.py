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
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from ..config import (
    VIEWPORT,
    Settings,
    clear_runtime_upstream,
    redact_url_credentials,
    set_runtime_upstream,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from ..download.auto import AutoDownloader
    from ..models import MediaTask
    from ..store import Store

logger = logging.getLogger("vcatcher.capture.session")

PROBE_INTERVAL_SECONDS = 2.0
_MAX_EVENTS = 500
#: While waiting for closing downloads, repeat their progress this often.
_QUIET_PROGRESS_INTERVAL = 5.0


@dataclass(slots=True)
class CaptureOptions:
    """Inputs for one capture run."""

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
        """Return the event as a plain dict for JSON transport."""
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


@dataclass(slots=True)
class _CaptureLoop:
    """Mutable state shared by the helpers that drive one capture loop."""

    context: Any
    page: Any
    browser: Any
    detector: Any
    auto: Any
    proxy_session: Any
    proxy_tail: Any
    listen: float
    watchers: list[_PageWatcher] = field(default_factory=list)
    capturing: bool = False
    deadline: float | None = None
    timed_out: bool = True
    reported: set[str] = field(default_factory=set)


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
        """Store the collaborators and start out idle and unarmed."""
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
        #: Live loop context, kept so an interrupt can cancel auto downloads.
        self._ctx: Any = None
        #: True once the loop is only finishing downloads; the window is closed.
        self._draining = False
        #: After ``stop()`` the console must not keep printing download ticks.
        self._quiet_auto = False
        self._last_quiet_emit = 0.0
        #: Wall-clock seconds spent starting the proxy and the browser.
        self._startup_cost: tuple[float, float] = (0.0, 0.0)

    def start(self) -> None:
        """Launch the capture thread, refusing to start twice."""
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
        self._quiet_auto = True
        self._stop.set()

    def cancel_downloads(self) -> None:
        """Stop in-flight auto downloads so the process can exit immediately."""
        ctx = self._ctx
        if ctx is not None and ctx.auto is not None:
            ctx.auto.cancel()

    def begin_capture(self) -> bool:
        """Start listening on an already-open browser; False if it cannot."""
        if not self.running or self._stop.is_set() or self._draining:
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
        while thread.is_alive():
            if deadline is not None and time.monotonic() >= deadline:
                return False
            thread.join(0.2)
        return True

    @property
    def running(self) -> bool:
        """Return whether the session is still in its running state."""
        # The state flips only after the terminal "done" event is recorded, so
        # snapshot/health callers never see a finished session without it.
        return self.state == "running"

    @property
    def draining(self) -> bool:
        """Return whether the browser is closed and only downloads remain."""
        return self._draining

    def auto_progress(self) -> dict[str, dict[str, Any]]:
        """Live auto-download progress, keyed by task id."""
        with self._lock:
            return {task_id: dict(value) for task_id, value in self._auto_progress.items()}

    def snapshot(self, *, events: int = 200) -> dict[str, Any]:
        """Return the session state, counts and the most recent events."""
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
            except Exception:
                logger.debug("capture event handler failed", exc_info=True)

    def _run(self) -> None:
        try:
            self._loop()
        except Exception as exc:
            logger.exception("capture session failed")
            self.error = f"{type(exc).__name__}: {exc}"
            self.state = "failed"
            self._emit("error", f"捕获失败：{self.error}")
        finally:
            self.finished_at = time.time()
            self._emit("done", f"会话结束，共识别 {len(self.task_ids)} 个任务")
            if self.state == "running":  # _loop already marks hard failures
                self.state = "finished"

    def _loop(self) -> None:
        """Open the browser and pump the capture loop until it stops."""
        from .browser import BrowserLaunchError, open_browser
        from .detector import MediaDetector

        settings = self.settings
        options = self.options
        startup = time.monotonic()
        proxy_session: Any = None
        proxy_tail: Any = None
        auto: AutoDownloader | None = None
        try:
            self._emit("info", "正在启动代理抓包…")
            proxy_session, proxy_tail = self._start_proxy()
            proxy_cost = time.monotonic() - startup
            if proxy_session is not None:
                # Downloads follow the upstream that actually answered, but the
                # user's configured value is never overwritten (it is persisted).
                set_runtime_upstream(settings, proxy_session.upstream, self)

            self._emit("info", "正在启动浏览器…")
            browser = self._browser_options(proxy_session)
            browser_cost = time.monotonic()
            listen = options.seconds if options.seconds is not None else settings.capture.listen_seconds

            def on_new(task: MediaTask) -> None:
                self._report_new(task, ctx.reported, auto)

            def on_update(task: MediaTask) -> None:
                self._report_update(task, ctx.reported, auto)

            detector = MediaDetector(self.store, settings, on_new=on_new, on_update=on_update)
            if self._auto_enabled():
                auto = self._create_auto_downloader()

            with open_browser(browser) as (context, page):
                self._startup_cost = (proxy_cost, time.monotonic() - browser_cost)
                ctx = _CaptureLoop(
                    context=context,
                    page=page,
                    browser=browser,
                    detector=detector,
                    auto=auto,
                    proxy_session=proxy_session,
                    proxy_tail=proxy_tail,
                    listen=listen,
                    reported=set(),
                )
                self._ctx = ctx
                self._pump(ctx)
        except BrowserLaunchError as exc:
            self.error = str(exc)
            self.state = "failed"
            self._emit("error", f"浏览器无法启动：{exc}")
        finally:
            try:
                self._shutdown(proxy_session, auto)
            finally:
                clear_runtime_upstream(settings, self)

    def _pump(self, ctx: _CaptureLoop) -> None:
        """Attach sniffers to the page, then poll until the loop stops."""
        self._emit(
            "info",
            f"浏览器已启动 channel={ctx.browser.channel} headless={ctx.browser.headless}"
            f"（代理 {self._startup_cost[0]:.1f}s / 浏览器 {self._startup_cost[1]:.1f}s）",
        )
        self._emit_backends(ctx.proxy_session, ctx.auto)
        self._install_probe(ctx.context)

        def watch(target: Any) -> None:
            self._watch_page(ctx, target)

        ctx.context.on("page", watch)
        if self._armed:
            watch(ctx.page)
        self._goto(ctx.page, self.options.url)
        self._sync_watcher_meta(ctx)

        if self._armed:
            self._emit("info", "请在页面中播放视频，识别结果会实时显示。")
        else:
            self._emit(
                "info",
                "浏览器已打开，但还没有开始识别：先登录 / 找到视频页，再点「开始捕获」。",
            )

        ctx.capturing = self._armed
        ctx.deadline = time.monotonic() + max(5.0, ctx.listen) if self._armed else None
        try:
            while not self._stop.is_set():
                self._arm_if_needed(ctx)
                if ctx.deadline is not None and time.monotonic() >= ctx.deadline:
                    break
                if not self._tick(ctx):
                    self._emit("info", "浏览器窗口已全部关闭。")
                    ctx.timed_out = False
                    break
                self._pause(ctx.page)
        finally:
            # Refuse a new arm as soon as the loop is ending, not only once
            # _shutdown starts (closing the browser/context can take a while).
            self._draining = True
        if ctx.timed_out:
            self._emit_stop_reason()

    def _tick(self, ctx: _CaptureLoop) -> bool:
        """Poll every tab, the proxy tail and auto downloads once."""
        now = time.monotonic()
        alive = self._context_alive(ctx) if not ctx.capturing else False
        for watcher in ctx.watchers:
            alive = self._poll_watcher(ctx, watcher, now) or alive
        self._poll_proxy(ctx)
        if ctx.auto is not None:
            ctx.auto.tick()
        return alive

    def _context_alive(self, ctx: _CaptureLoop) -> bool:
        """Return whether any page in the browser context is still open."""
        from playwright.sync_api import Error as PlaywrightError

        for target in ctx.context.pages:
            try:
                if not target.is_closed():
                    return True
            except PlaywrightError:
                continue
        return False

    def _poll_watcher(self, ctx: _CaptureLoop, watcher: _PageWatcher, now: float) -> bool:
        """Sample one tab, returning whether its page is still open."""
        from playwright.sync_api import Error as PlaywrightError

        try:
            if watcher.page.is_closed():
                return False
        except PlaywrightError:
            return False
        if ctx.capturing:
            self._sample_watcher(ctx, watcher, now)
        return True

    def _sample_watcher(self, ctx: _CaptureLoop, watcher: _PageWatcher, now: float) -> None:
        """Drain one tab's sniffer and probe the page when its turn comes."""
        from playwright.sync_api import Error as PlaywrightError

        from .injector import read_snapshot

        target = watcher.page
        sniffer = watcher.sniffer
        try:
            sniffer.current_page_url = target.url
        except PlaywrightError:
            return
        with contextlib.suppress(PlaywrightError):
            sniffer.current_title = target.title()
        if sniffer.current_title and sniffer.current_page_url:
            self.page_titles[sniffer.current_page_url] = sniffer.current_title
        for observation in sniffer.drain():
            ctx.detector.handle(observation)
        if now >= watcher.next_probe_at:
            watcher.next_probe_at = now + PROBE_INTERVAL_SECONDS
            snapshot = read_snapshot(target)
            if snapshot is not None:
                touched = ctx.detector.ingest_probe(snapshot, sniffer.current_page_url, sniffer.current_title)
                # Probe results (notably a duration measured after an earlier
                # threshold rejection) must reach the same auto-download path
                # as wire observations. DRM is only metadata, never a veto.
                for task in touched:
                    self._report_update(task, ctx.reported, ctx.auto)

    def _arm_if_needed(self, ctx: _CaptureLoop) -> None:
        """Start capture on request, attaching sniffers to every open page."""
        if ctx.capturing or not self._arm.is_set():
            return
        ctx.capturing = True
        ctx.deadline = time.monotonic() + max(5.0, ctx.listen)
        for target in ctx.context.pages:
            self._watch_page(ctx, target)
        self._sync_watcher_meta(ctx)
        self._emit(
            "info",
            "已开始识别。若视频已经在播，建议刷新页面再播一次，否则可能漏掉播放列表请求。",
        )

    def _watch_page(self, ctx: _CaptureLoop, target: Any) -> None:
        """Attach a CDP sniffer to ``target`` once capture is armed."""
        from playwright.sync_api import Error as PlaywrightError

        from .cdp import NetworkSniffer

        if not self._armed:
            return
        if any(watcher.page is target for watcher in ctx.watchers):
            return
        sniffer = NetworkSniffer()
        try:
            sniffer.attach(ctx.context, target)
        except PlaywrightError:
            return
        ctx.watchers.append(_PageWatcher(page=target, sniffer=sniffer))

    def _sync_watcher_meta(self, ctx: _CaptureLoop) -> None:
        """Refresh each sniffer's page URL and title."""
        from playwright.sync_api import Error as PlaywrightError

        for watcher in ctx.watchers:
            try:
                watcher.sniffer.current_page_url = watcher.page.url
            except PlaywrightError:
                continue
            with contextlib.suppress(PlaywrightError):
                watcher.sniffer.current_title = watcher.page.title()

    def _install_probe(self, context: Any) -> None:
        """Inject the page probe, warning instead of failing when it is blocked."""
        from playwright.sync_api import Error as PlaywrightError

        from .injector import install as install_probe

        try:
            install_probe(context)
        except PlaywrightError as exc:
            self._emit("warning", f"页面探针注入失败（仅影响 MSE/DRM 识别）：{exc}")

    def _goto(self, page: Any, url: str) -> None:
        """Open the target URL, warning when the page cannot be reached."""
        from playwright.sync_api import Error as PlaywrightError

        try:
            page.goto(url, wait_until="domcontentloaded")
        except PlaywrightError as exc:
            self._emit("warning", f"打开页面失败：{exc}（浏览器仍然打开，可手动输入网址）")

    def _poll_proxy(self, ctx: _CaptureLoop) -> None:
        """Give proxy events page context and hand them to the detector."""
        from .proxy import to_observation

        if ctx.proxy_tail is None or not ctx.capturing:
            return
        self._prime_proxy_context(ctx)
        for event in ctx.proxy_tail.poll():
            observation = to_observation(event)
            if observation is not None:
                ctx.detector.handle(observation)

    def _prime_proxy_context(self, ctx: _CaptureLoop) -> None:
        """Point the detector at the first open tab before proxy events arrive."""
        from playwright.sync_api import Error as PlaywrightError

        for watcher in ctx.watchers:
            try:
                if watcher.page.is_closed():
                    continue
                ctx.detector.current_page_url = watcher.page.url
            except PlaywrightError:
                continue
            with contextlib.suppress(PlaywrightError):
                ctx.detector.current_title = watcher.page.title()
            break

    def _pause(self, page: Any) -> None:
        """Wait one poll interval, even when the page dies mid-wait."""
        from playwright.sync_api import Error as PlaywrightError

        try:
            page.wait_for_timeout(300)
        except PlaywrightError:
            time.sleep(0.3)

    def _emit_stop_reason(self) -> None:
        """Report why the capture loop ended."""
        if self._stop.is_set():
            self._emit("info", "已手动停止监听。")
        else:
            self._emit("info", "监听时间到，已停止。")

    def _start_proxy(self) -> tuple[Any, Any]:
        """Start the mitmproxy sidecar unless it is disabled or unavailable."""
        from .proxy import MitmProxy, ProxyError, ProxyEventTail

        settings = self.settings
        options = self.options
        use_proxy = settings.capture.proxy.enabled if options.use_proxy is None else options.use_proxy
        if not use_proxy:
            return None, None

        proxy_session: Any = None
        proxy_tail: Any = None
        try:
            proxy_session = MitmProxy(settings)
            proxy_tail = ProxyEventTail(proxy_session.start())
        except ProxyError as exc:
            if proxy_session is not None:
                proxy_session.stop()
            if options.use_proxy is True:  # explicitly requested -> hard failure
                raise
            self._emit(
                "warning",
                f"代理抓包已跳过：{exc}。继续使用 CDP + 页面探针捕获。",
            )
            proxy_session = None
            proxy_tail = None
        except BaseException:
            if proxy_session is not None:
                proxy_session.stop()
            raise
        return proxy_session, proxy_tail

    def _browser_options(self, proxy_session: Any) -> Any:
        """Build the browser launch options from settings and proxy state."""
        from .browser import BrowserOptions

        settings = self.settings
        options = self.options
        return BrowserOptions(
            profile_dir=settings.profile_dir,
            headless=settings.capture.headless if options.headless is None else options.headless,
            channel=options.channel or settings.capture.channel,
            width=VIEWPORT[0],
            height=VIEWPORT[1],
            proxy_url=proxy_session.proxy_url if proxy_session else "",
            # mitmproxy re-signs TLS, so the capture profile must not verify it.
            ignore_https_errors=True,
        )

    def _create_auto_downloader(self) -> Any:
        """Create the auto downloader that watches this session's tasks."""
        from ..download.auto import AutoDownloader

        settings = self.settings
        return AutoDownloader(
            self.store,
            settings,
            min_seconds=settings.capture.auto_download_min_seconds,
            min_size_mb=settings.capture.auto_download_min_size_mb,
            on_event=self._on_auto_event,
        )

    def _on_auto_event(self, event: Any) -> None:
        """Record auto-download progress and forward it as a capture event."""
        from .detector import summarize_task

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
        if self._quiet_auto and kind == "auto-progress":
            # Keep a slow heartbeat while waiting, so the wait does not look frozen.
            now = time.monotonic()
            if now - self._last_quiet_emit < _QUIET_PROGRESS_INTERVAL:
                return
            self._last_quiet_emit = now
        self._emit(kind, message, event.task, data)

    def _report_new(self, task: MediaTask, reported: set[str], auto: Any) -> None:
        """Record a new task and announce it to the front end."""
        from .detector import summarize_task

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

    def _report_update(self, task: MediaTask, reported: set[str], auto: Any) -> None:
        """Announce a task update once it has something new to show."""
        from .detector import summarize_task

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

    def _emit_backends(self, proxy_session: Any, auto: Any) -> None:
        """Report which optional capture backends are active."""
        from ..download.auto import DEFAULT_SETTLE_SECONDS

        if proxy_session is not None:
            chain = redact_url_credentials(proxy_session.upstream) or "直连（未检测到 Clash）"
            self._emit(
                "info",
                f"代理链已启用：浏览器 → {proxy_session.proxy_url} → {chain}",
            )
        if auto is not None:
            self._emit("info", f"自动下载已开启（静默窗口 {DEFAULT_SETTLE_SECONDS:g} 秒）")

    def _shutdown(self, proxy_session: Any, auto: Any) -> None:
        """Stop the proxy sidecar and wait for in-flight auto downloads."""
        self._draining = True
        try:
            if proxy_session is not None:
                proxy_session.stop()
            if auto is None:
                return
            if auto.active:
                self._emit("info", "等待自动下载完成…（关闭浏览器不影响下载；再按一次 Ctrl+C 可放弃）")
            # One task is one video: let it finish instead of truncating the playlist.
            # A second Ctrl+C still cancels, and the workers are daemons, so nothing
            # blocks interpreter exit if the process really has to go.
            remaining = auto.finish()
            if remaining:
                self._emit("warning", f"{remaining} 个自动下载未完成，可稍后单独下载")
        finally:
            # A finished session retained by the panel must not keep its whole
            # auto-download history alive through the capture loop reference.
            self._ctx = None

    def _auto_enabled(self) -> bool:
        if self.options.auto_download is not None:
            return self.options.auto_download
        return self.settings.capture.auto_download
