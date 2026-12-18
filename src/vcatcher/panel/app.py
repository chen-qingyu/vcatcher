"""Localhost-only panel: capture, download, clean, config and doctor.

Binds ``127.0.0.1``, rejects non-loopback clients, and requires a per-process
token on every mutating call: any website can POST to localhost, and CORS only
stops it from reading the response.
"""

import logging
import secrets
import threading
import time
import webbrowser
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from pydantic import BaseModel

from ..capture.session import CaptureOptions, CaptureSession
from ..config import (
    PANEL_HOST,
    SENSITIVE_URL_SETTINGS,
    SETTING_HELP,
    ConfigError,
    Settings,
    redact_url_credentials,
    reload_settings,
    setting_leaves,
    update_setting,
)
from ..desktop import open_path, reveal_path
from ..models import MediaTask, TaskStatus

if TYPE_CHECKING:
    from ..store import Store

logger = logging.getLogger("vcatcher.panel")

# ``testclient`` is what Starlette's TestClient reports as the peer address.
_LOCAL_HOSTS = {"127.0.0.1", "::1", "localhost", "testclient"}
_LOCAL_HOSTNAMES = {"127.0.0.1", "localhost", "::1"}
# Not a credential: the real token is generated per run and injected into the page.
_TOKEN_PLACEHOLDER = "__VCATCHER_TOKEN__"  # noqa: S105
_WEB_DIR = Path(__file__).with_name("web")
_INDEX = _WEB_DIR / "index.html"
_ASSETS = _WEB_DIR / "assets"
_FRONTEND_MISSING = "前端资源尚未构建：请在 frontend/ 目录运行 npm install 和 npm run build"


@dataclass
class JobState:
    """In-memory state of one running download."""

    task_id: str
    status: str = "running"  # queued | running | completed | failed
    message: str = ""
    bytes_done: int = 0
    bytes_total: int | None = None
    completed: int = 0
    total: int = 0
    started_at: float = 0.0
    finished_at: float | None = None

    def to_dict(self) -> dict[str, Any]:
        """Return the job state as a JSON-ready mapping."""
        return {
            "task_id": self.task_id,
            "status": self.status,
            "message": self.message,
            "bytes_done": self.bytes_done,
            "bytes_total": self.bytes_total,
            "completed": self.completed,
            "total": self.total,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
        }


class JobRegistry:
    """Guards against starting the same task twice concurrently."""

    def __init__(self) -> None:
        """Start with an empty job table and an unlocked mutex."""
        self._jobs: dict[str, JobState] = {}
        self._lock = threading.Lock()

    def begin(self, task_id: str) -> JobState | None:
        """Claim the running slot for a task, or return None if it is taken."""
        with self._lock:
            current = self._jobs.get(task_id)
            if current is not None and current.status in {"queued", "running"}:
                return None
            job = JobState(task_id=task_id, started_at=time.time())
            self._jobs[task_id] = job
            return job

    def get(self, task_id: str) -> JobState | None:
        """Return the job tracked for a task, if any."""
        with self._lock:
            return self._jobs.get(task_id)

    def finish(self, task_id: str, status: str, message: str = "") -> None:
        """Mark a job as finished, recording its final status and message."""
        with self._lock:
            job = self._jobs.get(task_id)
            if job is not None:
                job.status = status
                job.message = message
                job.finished_at = time.time()

    def running(self) -> dict[str, JobState]:
        """Return a snapshot of jobs that are running or waiting for a slot."""
        with self._lock:
            return {key: job for key, job in self._jobs.items() if job.status in {"queued", "running"}}


class CaptureRequest(BaseModel):
    """Body of a POST /api/capture request."""

    url: str
    headless: bool | None = None
    channel: str | None = None
    seconds: float | None = None
    use_proxy: bool | None = None
    auto_download: bool | None = None
    # True = only open the browser; call /api/capture/arm to start listening.
    open_only: bool = False


class CleanRequest(BaseModel):
    """Body of a POST /api/clean request."""

    failed: bool = False
    completed: bool = False
    everything: bool = False


class ConfigUpdate(BaseModel):
    """Body of a single config value update."""

    path: str
    value: str


class DeleteTasksRequest(BaseModel):
    """Body of a bulk task deletion request."""

    ids: list[str] = []


def _require_local(request: Request) -> None:
    """Reject non-loopback peers and foreign Host headers (DNS rebinding)."""
    peer = request.client.host if request.client else ""
    if peer not in _LOCAL_HOSTS:
        raise HTTPException(status_code=403, detail="面板仅允许本机访问")
    raw_host = request.headers.get("host", "")
    try:
        hostname = (urlsplit(f"//{raw_host}").hostname or "").rstrip(".").lower()
    except ValueError:
        hostname = ""
    allowed = _LOCAL_HOSTNAMES | ({"testserver"} if peer == "testclient" else set())
    if hostname not in allowed:
        raise HTTPException(status_code=403, detail="面板只接受本机 Host 访问")


def _require_token(request: Request, x_vcatcher_token: str = Header(default="")) -> None:
    """Refuse a mutating call without the per-process panel token."""
    expected = request.app.state.token
    # compare_digest raises TypeError for non-ASCII str values; compare bytes.
    if not x_vcatcher_token or not secrets.compare_digest(
        x_vcatcher_token.encode("utf-8"), expected.encode("utf-8")
    ):
        raise HTTPException(status_code=403, detail="缺少或无效的本地令牌")


# GET routes only need the loopback guard; mutating routes also need the token.
_LOCAL_DEPS = [Depends(_require_local)]
_TOKEN_DEPS = [*_LOCAL_DEPS, Depends(_require_token)]


def _auto_progress(app: FastAPI) -> dict[str, dict[str, Any]]:
    """Progress of auto downloads, which never register a manual job."""
    capture = app.state.capture
    if capture is not None and getattr(capture, "running", False):
        return capture.auto_progress()
    return {}


def _config_payload(settings: Settings) -> dict[str, Any]:
    """Build the config payload shared by the config endpoints."""
    values = {}
    for path, value in setting_leaves(settings):
        type_name = _value_type(value)
        if type_name == "path":
            continue  # exposed through "paths" instead
        shown: Any = value
        if path in SENSITIVE_URL_SETTINGS and isinstance(value, str):
            shown = redact_url_credentials(value)
        values[path] = {
            "value": shown,
            "type": type_name,
            "help": SETTING_HELP.get(path, ""),
            "has_credentials": path in SENSITIVE_URL_SETTINGS and shown != value,
        }
    return {
        "config_path": str(settings.config_path or (settings.home / "config.toml")),
        "values": values,
        "paths": {
            "home": str(settings.home),
            "db": str(settings.db_path),
            "logs": str(settings.log_dir),
            "work": str(settings.work_dir),
            "output": str(settings.output_dir),
            "profile": str(settings.profile_dir),
            "proxy": str(settings.proxy_dir),
        },
    }


def create_app(
    settings: Settings,
    store: Store,
    *,
    token: str | None = None,
    jobs: JobRegistry | None = None,
) -> FastAPI:
    """Build the panel app with every route bound to localhost only."""
    app = FastAPI(title="vcatcher panel", docs_url=None, redoc_url=None, openapi_url=None)
    app.state.settings = settings
    app.state.store = store
    app.state.token = token or secrets.token_urlsafe(24)
    app.state.jobs = jobs or JobRegistry()
    from ..download.pipeline import recover_interrupted_tasks
    from ..download.scheduler import get_scheduler

    app.state.scheduler = get_scheduler(settings)
    recover_interrupted_tasks(store, settings)
    app.state.capture = None
    app.state.capture_lock = threading.Lock()

    _register_index_route(app)
    _register_task_routes(app, settings, store)
    _register_download_routes(app, store)
    _register_delete_routes(app, store)
    _register_output_routes(app, settings, store)
    _register_capture_routes(app, settings, store)
    _register_capture_status_routes(app)
    _register_clean_routes(app, settings, store)
    _register_config_routes(app, settings)
    _register_doctor_route(app, settings, store)
    _register_health_route(app, settings)
    return app


def _register_index_route(app: FastAPI) -> None:
    @app.get("/", response_class=HTMLResponse, dependencies=_LOCAL_DEPS)
    def index(request: Request) -> HTMLResponse:
        if not _INDEX.is_file():
            raise HTTPException(status_code=503, detail=_FRONTEND_MISSING)
        html = _INDEX.read_text(encoding="utf-8").replace(_TOKEN_PLACEHOLDER, request.app.state.token)
        if _TOKEN_PLACEHOLDER in html:
            raise HTTPException(status_code=503, detail="前端构建产物缺少令牌占位符，请重新构建")
        # The page is a build artifact of this process: never let a stale copy
        # from the browser cache keep an old refresh interval alive.
        return HTMLResponse(html, headers={"Cache-Control": "no-store"})

    @app.get("/assets/{asset_path:path}", response_class=FileResponse, dependencies=_LOCAL_DEPS)
    def asset(asset_path: str) -> FileResponse:
        """Serve hashed Vite assets without allowing reads outside the bundle."""
        root = _ASSETS.resolve()
        target = (root / asset_path).resolve()
        if not target.is_relative_to(root) or not target.is_file():
            raise HTTPException(status_code=404, detail="静态资源不存在")
        return FileResponse(
            target,
            headers={"Cache-Control": "public, max-age=31536000, immutable"},
        )


def _register_task_routes(app: FastAPI, settings: Settings, store: Store) -> None:
    @app.get("/api/tasks", dependencies=_LOCAL_DEPS)
    def list_tasks(limit: int = 100, status: str | None = None, kind: str | None = None) -> JSONResponse:
        parsed: TaskStatus | None = None
        if status:
            try:
                parsed = TaskStatus(status)
            except ValueError:
                raise HTTPException(status_code=400, detail=f"未知状态：{status}") from None
        tasks = store.list_tasks(status=parsed, kind=kind or None, limit=max(1, min(limit, 500)))
        auto = _auto_progress(app)
        return JSONResponse(
            {
                "tasks": [
                    _task_payload(task, app.state.jobs.get(task.id), auto.get(task.id)) for task in tasks
                ],
                "counts": store.counts(),
                "output_dir": str(settings.output_dir),
                # The panel collapses tasks below these thresholds by default.
                "filter": {
                    "min_seconds": settings.capture.auto_download_min_seconds,
                    "min_size_mb": settings.capture.auto_download_min_size_mb,
                },
            }
        )

    @app.get("/api/tasks/{task_id}", dependencies=_LOCAL_DEPS)
    def task_detail(task_id: str) -> JSONResponse:
        task = _resolve(store, task_id)
        auto = _auto_progress(app).get(task.id)
        return JSONResponse(
            {
                "task": _task_payload(task, app.state.jobs.get(task.id), auto, detailed=True),
                "logs": store.logs(task.id, limit=200),
                "job": _job_payload(app.state.jobs.get(task.id)) or auto,
            }
        )


def _register_download_routes(app: FastAPI, store: Store) -> None:  # noqa: C901 - two download routes
    @app.post("/api/tasks/{task_id}/download", dependencies=_TOKEN_DEPS)
    def start_download(
        task_id: str,
        force: bool = False,
        keep_segments: bool | None = None,
        output_dir: str | None = None,
    ) -> JSONResponse:
        task = _resolve(store, task_id)
        if task.extra.get("downloadable") is False or task.kind.value == "blob":
            raise HTTPException(status_code=400, detail=task.error or "该任务无法下载")

        job = app.state.jobs.begin(task.id)
        if job is None:
            raise HTTPException(status_code=409, detail="该任务正在下载中")

        job.status = "queued"
        job.message = "排队中"
        entry = _submit_job(
            app,
            job,
            lambda: _run_job(app, task.id, force, keep_segments, output_dir),
        )
        if entry.error is not None:
            raise HTTPException(status_code=500, detail=f"无法启动下载线程：{entry.error}")
        return JSONResponse({"job": job.to_dict()}, status_code=202)

    @app.post("/api/download/pending", dependencies=_TOKEN_DEPS)
    def download_pending(force: bool = False) -> JSONResponse:
        """Queue every task that is waiting to be downloaded (or failed)."""
        ready = {TaskStatus.DISCOVERED, TaskStatus.READY, TaskStatus.FAILED}
        started: list[str] = []
        queued: list[str] = []
        failed: list[dict[str, str]] = []
        for task in store.list_tasks(limit=500):
            if task.status not in ready:
                continue
            if task.extra.get("downloadable") is False or task.kind.value == "blob":
                continue
            job = app.state.jobs.begin(task.id)
            if job is None:
                continue
            job.status = "queued"
            job.message = "排队中"
            entry = _submit_job(app, job, lambda task_id=task.id: _run_job(app, task_id, force, None, None))
            if entry.error is not None:
                failed.append({"id": task.id, "error": f"无法启动下载线程：{entry.error}"})
                continue
            started.append(task.id)
            if not entry.started:
                queued.append(task.id)
        return JSONResponse({"started": started, "queued": queued, "failed": failed}, status_code=202)


def _register_delete_routes(app: FastAPI, store: Store) -> None:
    @app.delete("/api/tasks/{task_id}", dependencies=_TOKEN_DEPS)
    def delete_task(task_id: str) -> JSONResponse:
        task = _resolve(store, task_id)
        job = app.state.jobs.get(task.id)
        busy = task.status in {TaskStatus.DOWNLOADING, TaskStatus.MERGING}
        if busy or (job is not None and job.status in {"queued", "running"}):
            raise HTTPException(status_code=409, detail="任务正在下载中，不能删除")
        return JSONResponse({"deleted": store.delete_task(task.id)})

    @app.post("/api/tasks/delete", dependencies=_TOKEN_DEPS)
    def delete_tasks(payload: DeleteTasksRequest) -> JSONResponse:
        """Delete several task records at once; running jobs are skipped."""
        if not payload.ids:
            raise HTTPException(status_code=400, detail="没有选中任何任务")
        running = {job.task_id for job in app.state.jobs.running().values()}
        deleted: list[str] = []
        skipped: list[dict[str, str]] = []
        for task_id in payload.ids:
            task = store.get_task(task_id)
            if task is None:
                skipped.append({"id": task_id, "reason": "任务不存在"})
                continue
            if task.id in running or task.status in {
                TaskStatus.DOWNLOADING,
                TaskStatus.MERGING,
            }:
                skipped.append({"id": task.id, "reason": "正在下载中"})
                continue
            if store.delete_task(task.id):
                deleted.append(task.id)
            else:
                skipped.append({"id": task.id, "reason": "删除失败"})
        return JSONResponse({"deleted": deleted, "skipped": skipped})


def _register_output_routes(app: FastAPI, settings: Settings, store: Store) -> None:
    @app.post("/api/tasks/{task_id}/reveal", dependencies=_TOKEN_DEPS)
    def reveal_output(task_id: str) -> JSONResponse:
        """Show the finished file (or the output directory) in the file manager."""
        task = _resolve(store, task_id)
        target = Path(task.output_path) if task.output_path else None
        if target is not None and target.exists():
            reveal_path(target, select=True)
            return JSONResponse({"revealed": str(target), "folder": str(target.parent)})
        folder = settings.output_dir
        if folder.exists():
            reveal_path(folder, select=False)
            return JSONResponse({"revealed": str(folder), "folder": str(folder)})
        raise HTTPException(status_code=404, detail=f"目录不存在：{folder}")

    @app.post("/api/open/output-dir", dependencies=_TOKEN_DEPS)
    def open_output_dir() -> JSONResponse:
        folder = settings.output_dir
        if not folder.exists():
            folder.mkdir(parents=True, exist_ok=True)
        reveal_path(folder, select=False)
        return JSONResponse({"revealed": str(folder)})

    @app.post("/api/tasks/{task_id}/open", dependencies=_TOKEN_DEPS)
    def open_output(task_id: str) -> JSONResponse:
        """Open the finished file with the OS default player."""
        task = _resolve(store, task_id)
        if not task.output_path:
            raise HTTPException(status_code=404, detail="该任务还没有输出文件")
        target = Path(task.output_path)
        if not target.exists():
            raise HTTPException(status_code=404, detail=f"文件已不存在：{target}")
        try:
            open_path(target)
        except OSError as exc:
            raise HTTPException(status_code=500, detail=f"无法打开：{exc}") from None
        return JSONResponse({"opened": str(target)})


def _register_capture_routes(app: FastAPI, settings: Settings, store: Store) -> None:
    @app.post("/api/capture", dependencies=_TOKEN_DEPS)
    def start_capture(payload: CaptureRequest) -> JSONResponse:
        url = payload.url.strip()
        if not url.lower().startswith(("http://", "https://")):
            raise HTTPException(status_code=400, detail="URL 必须以 http:// 或 https:// 开头")
        if payload.seconds is not None and payload.seconds <= 0:
            raise HTTPException(status_code=400, detail="监听时长必须大于 0 秒")

        with app.state.capture_lock:
            current: CaptureSession | None = app.state.capture
            # A closed browser may still be draining one download; that must not
            # block starting a new capture.
            if current is not None and current.running and not current.draining:
                raise HTTPException(status_code=409, detail="已有捕获会话在运行，请先停止")
            session = CaptureSession(
                settings,
                store,
                CaptureOptions(
                    url=url,
                    headless=payload.headless,
                    channel=(payload.channel or "").strip(),
                    seconds=payload.seconds,
                    use_proxy=payload.use_proxy,
                    auto_download=payload.auto_download,
                    start_armed=not payload.open_only,
                ),
                # The panel UI polls events itself; mirror progress in the
                # console so a long auto download does not look frozen.
                on_event=_log_auto_progress,
            )
            try:
                session.start()
            except RuntimeError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from None
            app.state.capture = session
        return JSONResponse({"capture": session.snapshot()}, status_code=202)

    @app.post("/api/capture/arm", dependencies=_TOKEN_DEPS)
    def arm_capture() -> JSONResponse:
        """Start listening on the browser opened by an earlier open-only call."""
        session: CaptureSession | None = app.state.capture
        if session is None or not session.running:
            raise HTTPException(status_code=409, detail="没有正在运行的浏览器会话")
        if not session.begin_capture():
            raise HTTPException(status_code=409, detail="会话已结束，请重新打开浏览器")
        return JSONResponse({"capture": session.snapshot()})


def _register_capture_status_routes(app: FastAPI) -> None:
    @app.get("/api/capture", dependencies=_LOCAL_DEPS)
    def capture_status(events: int = 200) -> JSONResponse:
        session: CaptureSession | None = app.state.capture
        return JSONResponse(
            {"capture": session.snapshot(events=max(20, min(events, 500))) if session else None}
        )

    @app.post("/api/capture/stop", dependencies=_TOKEN_DEPS)
    def stop_capture() -> JSONResponse:
        session: CaptureSession | None = app.state.capture
        if session is None or not session.running:
            return JSONResponse({"stopped": False})
        session.stop()
        return JSONResponse({"stopped": True})


def _register_clean_routes(app: FastAPI, settings: Settings, store: Store) -> None:
    @app.get("/api/clean", dependencies=_LOCAL_DEPS)
    def clean_preview(
        failed: bool = False, completed: bool = False, everything: bool = False
    ) -> JSONResponse:
        from ..download.cleanup import build_plan, work_root

        plan = build_plan(settings, store, failed=failed, completed=completed, everything=everything)
        return JSONResponse(
            {
                "remove": [_clean_entry(entry) for entry in plan.remove],
                "keep": [_clean_entry(entry) for entry in plan.keep],
                "total_bytes": plan.total_bytes,
                "work_root": str(work_root(settings)),
            }
        )

    @app.post("/api/clean", dependencies=_TOKEN_DEPS)
    def clean_apply(payload: CleanRequest) -> JSONResponse:
        from ..download.cleanup import apply_plan, build_plan

        running = {job.task_id for job in app.state.jobs.running().values()}
        plan = build_plan(
            settings,
            store,
            failed=payload.failed,
            completed=payload.completed,
            everything=payload.everything,
        )
        # A directory being written right now must never be swept away.
        plan.remove = [entry for entry in plan.remove if entry.path.name not in running]
        done = apply_plan(plan)
        return JSONResponse(
            {
                "removed": [_clean_entry(entry) for entry in done.remove],
                "bytes": done.total_bytes,
                "errors": [_clean_entry(entry) for entry in done.keep if entry.reason.startswith("删除失败")],
            }
        )


def _register_config_routes(app: FastAPI, settings: Settings) -> None:
    @app.get("/api/config", dependencies=_LOCAL_DEPS)
    def config_show() -> JSONResponse:
        return JSONResponse(_config_payload(settings))

    @app.post("/api/config/reload", dependencies=_TOKEN_DEPS)
    def config_reload() -> JSONResponse:
        try:
            reload_settings(settings)
        except ConfigError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None
        return JSONResponse(_config_payload(settings))

    @app.post("/api/config", dependencies=_TOKEN_DEPS)
    def config_set(payload: ConfigUpdate) -> JSONResponse:
        try:
            value = update_setting(settings, payload.path, payload.value)
        except KeyError:
            raise HTTPException(status_code=404, detail=f"未知配置项：{payload.path}") from None
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None
        except OSError as exc:
            raise HTTPException(status_code=500, detail=f"保存配置失败：{exc}") from None
        shown: Any = value
        if payload.path in SENSITIVE_URL_SETTINGS and isinstance(value, str):
            shown = redact_url_credentials(value)
        saved = settings.config_path or (settings.home / "config.toml")
        return JSONResponse({"path": payload.path, "value": shown, "saved": str(saved)})


def _register_doctor_route(app: FastAPI, settings: Settings, store: Store) -> None:
    @app.get("/api/doctor", dependencies=_LOCAL_DEPS)
    def doctor() -> JSONResponse:
        from ..doctor import run_checks

        checks = run_checks(settings, store)
        return JSONResponse(
            {
                "checks": [check.to_dict() for check in checks],
                "ok": all(check.ok for check in checks),
            }
        )


def _register_health_route(app: FastAPI, settings: Settings) -> None:
    @app.get("/api/health", dependencies=_LOCAL_DEPS)
    def health() -> JSONResponse:
        session: CaptureSession | None = app.state.capture
        return JSONResponse(
            {
                "ok": True,
                "version": _version(),
                "running": list(app.state.jobs.running()),
                "capturing": bool(session and session.running),
                "home": str(settings.home),
            }
        )


def _log_auto_progress(event: Any) -> None:
    if getattr(event, "kind", "") == "auto-progress":
        logger.info("%s", event.message)


def _load_task(store: Store, task_id: str) -> MediaTask:
    """Return a task record, or raise PipelineError when it has vanished."""
    from ..download.pipeline import PipelineError

    task = store.get_task(task_id)
    if task is None:
        raise PipelineError("任务不存在")
    return task


def _submit_job(app: FastAPI, job: JobState, fn: Any) -> Any:
    """Submit a panel job to the shared bounded scheduler."""
    jobs: JobRegistry = app.state.jobs

    def on_start() -> None:
        job.status = "running"
        job.message = "下载中"

    def on_error(exc: Exception) -> None:
        jobs.finish(job.task_id, "failed", f"无法启动下载线程：{exc}")

    return app.state.scheduler.submit(
        fn,
        name=f"job-{job.task_id}",
        on_start=on_start,
        on_error=on_error,
    )


def _run_job(
    app: FastAPI,
    task_id: str,
    force: bool,
    keep_segments: bool | None = None,
    output_dir: str | None = None,
) -> None:
    from ..download.pipeline import PipelineError, TaskPipeline

    store: Store = app.state.store
    settings: Settings = app.state.settings
    jobs: JobRegistry = app.state.jobs
    job = jobs.get(task_id)

    def on_progress(event: Any) -> None:
        if job is not None:
            job.bytes_done = max(0, event.bytes_done)
            job.bytes_total = event.bytes_total
            job.completed = event.completed
            job.total = event.total
            job.message = f"{event.completed}/{event.total}" if event.total else "下载中"

    pipeline = TaskPipeline(store, settings, on_progress=on_progress)
    try:
        task = _load_task(store, task_id)
        outcome = pipeline.run(
            task,
            force=force,
            output_dir=Path(output_dir).expanduser() if output_dir else None,
            keep_segments=keep_segments,
        )
        jobs.finish(task_id, "completed", str(outcome.output or "已完成"))
    except PipelineError as exc:
        jobs.finish(task_id, "failed", str(exc))
    except Exception as exc:  # noqa: BLE001 - a job must never die silently
        jobs.finish(task_id, "failed", f"{type(exc).__name__}: {exc}")


def _clean_entry(entry: Any) -> dict[str, Any]:
    return {"id": entry.path.name, "size": entry.size, "reason": entry.reason, "path": str(entry.path)}


def _value_type(value: Any) -> str:
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, int):
        return "int"
    if isinstance(value, float):
        return "float"
    if isinstance(value, list):
        return "list"
    if isinstance(value, (str, Path)):
        return "str" if isinstance(value, str) else "path"
    return "other"


def _version() -> str:
    from .. import __version__

    return __version__


def _resolve(store: Store, task_id: str) -> MediaTask:
    try:
        return store.resolve_task(task_id)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"任务不存在：{task_id}") from None
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None


def _task_payload(
    task: MediaTask,
    job: JobState | None,
    auto_job: dict[str, Any] | None = None,
    *,
    detailed: bool = False,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "id": task.id,
        "kind": task.kind.value,
        "status": task.status.value,
        "title": task.title,
        "url": task.url,
        "page_url": task.page_url,
        "mime": task.mime,
        "source": task.source,
        "size_bytes": task.size_bytes,
        "segments": task.segment_count,
        "duration": task.effective_duration,
        "output_path": task.output_path,
        "error": task.error,
        "created_at": task.created_at,
        "updated_at": task.updated_at,
        "drm": bool(task.extra.get("drm")),
        "mse": bool(task.extra.get("mse")),
        "downloadable": task.extra.get("downloadable", True) is not False,
        "job": _job_payload(job) if job is not None else auto_job,
    }
    if detailed:
        payload["extra"] = {k: v for k, v in task.extra.items() if k != "manifest_warnings"}
        payload["headers"] = sorted(task.headers)
    return payload


def _job_payload(job: JobState | None) -> dict[str, Any] | None:
    return job.to_dict() if job is not None else None


def serve(
    settings: Settings,
    store: Store,
    *,
    port: int | None = None,
    open_browser: bool | None = None,
) -> None:
    """Run the panel until interrupted."""
    import socket

    import uvicorn

    host = PANEL_HOST
    listen_port = port or settings.panel.port
    should_open = settings.panel.auto_open if open_browser is None else open_browser
    url = f"http://{host}:{listen_port}/"

    app = create_app(settings, store)
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind((host, listen_port))
        sock.set_inheritable(True)
        server = uvicorn.Server(uvicorn.Config(app, host=host, port=listen_port, log_level="warning"))
        if should_open:
            threading.Thread(
                target=_open_when_started,
                args=(server, url),
                name="vcatcher-panel-open",
                daemon=True,
            ).start()
        server.run(sockets=[sock])
    finally:
        sock.close()


def _open_when_started(server: Any, url: str, timeout: float = 30.0) -> None:
    """Open the panel only after uvicorn reports that it is actually serving."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline and not server.should_exit:
        if server.started:
            webbrowser.open(url)
            return
        time.sleep(0.05)
