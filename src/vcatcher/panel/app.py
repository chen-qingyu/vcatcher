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
from typing import Any

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel

from ..capture.session import CaptureOptions, CaptureSession
from ..config import (
    PANEL_HOST,
    SETTING_HELP,
    ConfigError,
    Settings,
    reload_settings,
    save_settings,
    set_value,
    setting_leaves,
)
from ..desktop import open_path, reveal_path
from ..models import MediaTask, TaskStatus
from ..store import Store

logger = logging.getLogger("vcatcher.panel")

# ``testclient`` is what Starlette's TestClient reports as the peer address.
_LOCAL_HOSTS = {"127.0.0.1", "::1", "localhost", "testclient"}
_TOKEN_PLACEHOLDER = "__VCATCHER_TOKEN__"
_INDEX = Path(__file__).with_name("index.html")


@dataclass
class JobState:
    """In-memory state of one running download."""

    task_id: str
    status: str = "running"  # running | completed | failed
    message: str = ""
    bytes_done: int = 0
    bytes_total: int | None = None
    completed: int = 0
    total: int = 0
    started_at: float = 0.0
    finished_at: float | None = None

    def to_dict(self) -> dict[str, Any]:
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
        self._jobs: dict[str, JobState] = {}
        self._lock = threading.Lock()

    def begin(self, task_id: str) -> JobState | None:
        with self._lock:
            current = self._jobs.get(task_id)
            if current is not None and current.status == "running":
                return None
            job = JobState(task_id=task_id, started_at=time.time())
            self._jobs[task_id] = job
            return job

    def get(self, task_id: str) -> JobState | None:
        with self._lock:
            return self._jobs.get(task_id)

    def finish(self, task_id: str, status: str, message: str = "") -> None:
        with self._lock:
            job = self._jobs.get(task_id)
            if job is not None:
                job.status = status
                job.message = message
                job.finished_at = time.time()

    def running(self) -> dict[str, JobState]:
        with self._lock:
            return {key: job for key, job in self._jobs.items() if job.status == "running"}


class CaptureRequest(BaseModel):
    url: str
    headless: bool | None = None
    channel: str | None = None
    seconds: float | None = None
    use_proxy: bool | None = None
    auto_download: bool | None = None
    # True = only open the browser; call /api/capture/arm to start listening.
    open_only: bool = False


class CleanRequest(BaseModel):
    failed: bool = False
    completed: bool = False
    everything: bool = False


class ConfigUpdate(BaseModel):
    path: str
    value: str


class DeleteTasksRequest(BaseModel):
    ids: list[str] = []


def create_app(
    settings: Settings,
    store: Store,
    *,
    token: str | None = None,
    jobs: JobRegistry | None = None,
) -> FastAPI:
    app = FastAPI(title="vcatcher panel", docs_url=None, redoc_url=None, openapi_url=None)
    app.state.settings = settings
    app.state.store = store
    app.state.token = token or secrets.token_urlsafe(24)
    app.state.jobs = jobs or JobRegistry()
    app.state.capture = None
    app.state.capture_lock = threading.Lock()

    def require_local(request: Request) -> None:
        peer = request.client.host if request.client else ""
        if peer not in _LOCAL_HOSTS:
            raise HTTPException(status_code=403, detail="面板仅允许本机访问")

    def require_token(
        request: Request, x_vcatcher_token: str = Header(default="")
    ) -> None:
        expected = request.app.state.token
        if not x_vcatcher_token or not secrets.compare_digest(x_vcatcher_token, expected):
            raise HTTPException(status_code=403, detail="缺少或无效的本地令牌")

    local = [Depends(require_local)]

    def _auto_progress() -> dict[str, dict[str, Any]]:
        """Progress of auto downloads, which never register a manual job."""
        capture = app.state.capture
        if capture is not None and getattr(capture, "running", False):
            return capture.auto_progress()
        return {}

    @app.get("/", response_class=HTMLResponse, dependencies=local)
    def index(request: Request) -> HTMLResponse:
        html = _INDEX.read_text(encoding="utf-8").replace(
            _TOKEN_PLACEHOLDER, request.app.state.token
        )
        return HTMLResponse(html)

    @app.get("/api/tasks", dependencies=local)
    def list_tasks(
        limit: int = 100, status: str | None = None, kind: str | None = None
    ) -> JSONResponse:
        parsed: TaskStatus | None = None
        if status:
            try:
                parsed = TaskStatus(status)
            except ValueError:
                raise HTTPException(status_code=400, detail=f"未知状态：{status}") from None
        tasks = store.list_tasks(
            status=parsed, kind=kind or None, limit=max(1, min(limit, 500))
        )
        auto = _auto_progress()
        return JSONResponse(
            {
                "tasks": [
                    _task_payload(task, app.state.jobs.get(task.id), auto.get(task.id))
                    for task in tasks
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

    @app.get("/api/tasks/{task_id}", dependencies=local)
    def task_detail(task_id: str) -> JSONResponse:
        task = _resolve(store, task_id)
        auto = _auto_progress().get(task.id)
        return JSONResponse(
            {
                "task": _task_payload(
                    task, app.state.jobs.get(task.id), auto, detailed=True
                ),
                "logs": store.logs(task.id, limit=200),
                "job": _job_payload(app.state.jobs.get(task.id)) or auto,
            }
        )

    @app.post("/api/tasks/{task_id}/download", dependencies=[*local, Depends(require_token)])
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

        thread = threading.Thread(
            target=_run_job,
            args=(app, task.id, force, keep_segments, output_dir),
            name=f"vcatcher-job-{task.id}",
            daemon=True,
        )
        thread.start()
        return JSONResponse({"job": job.to_dict()}, status_code=202)

    @app.post("/api/download/pending", dependencies=[*local, Depends(require_token)])
    def download_pending(force: bool = False) -> JSONResponse:
        """Queue every task that is waiting to be downloaded (or failed)."""
        ready = {TaskStatus.DISCOVERED, TaskStatus.READY, TaskStatus.FAILED}
        started: list[str] = []
        for task in store.list_tasks(limit=500):
            if task.status not in ready:
                continue
            if task.extra.get("downloadable") is False or task.kind.value == "blob":
                continue
            if app.state.jobs.begin(task.id) is None:
                continue
            threading.Thread(
                target=_run_job,
                args=(app, task.id, force, None, None),
                name=f"vcatcher-job-{task.id}",
                daemon=True,
            ).start()
            started.append(task.id)
        return JSONResponse({"started": started}, status_code=202)

    @app.delete(
        "/api/tasks/{task_id}", dependencies=[*local, Depends(require_token)]
    )
    def delete_task(task_id: str) -> JSONResponse:
        task = _resolve(store, task_id)
        job = app.state.jobs.get(task.id)
        busy = task.status in {TaskStatus.DOWNLOADING, TaskStatus.MERGING}
        if busy or (job is not None and job.status == "running"):
            raise HTTPException(status_code=409, detail="任务正在下载中，不能删除")
        return JSONResponse({"deleted": store.delete_task(task.id)})

    @app.post("/api/tasks/delete", dependencies=[*local, Depends(require_token)])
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

    @app.post("/api/tasks/{task_id}/reveal", dependencies=[*local, Depends(require_token)])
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

    @app.post("/api/open/output-dir", dependencies=[*local, Depends(require_token)])
    def open_output_dir() -> JSONResponse:
        folder = settings.output_dir
        if not folder.exists():
            folder.mkdir(parents=True, exist_ok=True)
        reveal_path(folder, select=False)
        return JSONResponse({"revealed": str(folder)})

    @app.post("/api/tasks/{task_id}/open", dependencies=[*local, Depends(require_token)])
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

    @app.post("/api/capture", dependencies=[*local, Depends(require_token)])
    def start_capture(payload: CaptureRequest) -> JSONResponse:
        url = payload.url.strip()
        if not url.lower().startswith(("http://", "https://")):
            raise HTTPException(status_code=400, detail="URL 必须以 http:// 或 https:// 开头")
        if payload.seconds is not None and payload.seconds <= 0:
            raise HTTPException(status_code=400, detail="监听时长必须大于 0 秒")

        with app.state.capture_lock:
            current: CaptureSession | None = app.state.capture
            if current is not None and current.running:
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

    @app.post("/api/capture/arm", dependencies=[*local, Depends(require_token)])
    def arm_capture() -> JSONResponse:
        """Start listening on the browser opened by an earlier open-only call."""
        session: CaptureSession | None = app.state.capture
        if session is None or not session.running:
            raise HTTPException(status_code=409, detail="没有正在运行的浏览器会话")
        if not session.begin_capture():
            raise HTTPException(status_code=409, detail="会话已结束，请重新打开浏览器")
        return JSONResponse({"capture": session.snapshot()})

    @app.get("/api/capture", dependencies=local)
    def capture_status(events: int = 200) -> JSONResponse:
        session: CaptureSession | None = app.state.capture
        return JSONResponse(
            {"capture": session.snapshot(events=max(20, min(events, 500))) if session else None}
        )

    @app.post("/api/capture/stop", dependencies=[*local, Depends(require_token)])
    def stop_capture() -> JSONResponse:
        session: CaptureSession | None = app.state.capture
        if session is None or not session.running:
            return JSONResponse({"stopped": False})
        session.stop()
        return JSONResponse({"stopped": True})

    @app.get("/api/clean", dependencies=local)
    def clean_preview(
        failed: bool = False, completed: bool = False, everything: bool = False
    ) -> JSONResponse:
        from ..download.cleanup import build_plan, work_root

        plan = build_plan(
            settings, store, failed=failed, completed=completed, everything=everything
        )
        return JSONResponse(
            {
                "remove": [_clean_entry(entry) for entry in plan.remove],
                "keep": [_clean_entry(entry) for entry in plan.keep],
                "total_bytes": plan.total_bytes,
                "work_root": str(work_root(settings)),
            }
        )

    @app.post("/api/clean", dependencies=[*local, Depends(require_token)])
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
                "errors": [
                    _clean_entry(entry)
                    for entry in done.keep
                    if entry.reason.startswith("删除失败")
                ],
            }
        )

    def config_payload() -> dict[str, Any]:
        values = {}
        for path, value in setting_leaves(settings):
            type_name = _value_type(value)
            if type_name == "path":
                continue  # exposed through "paths" instead
            values[path] = {
                "value": value,
                "type": type_name,
                "help": SETTING_HELP.get(path, ""),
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

    @app.get("/api/config", dependencies=local)
    def config_show() -> JSONResponse:
        return JSONResponse(config_payload())

    @app.post("/api/config/reload", dependencies=[*local, Depends(require_token)])
    def config_reload() -> JSONResponse:
        try:
            reload_settings(settings)
        except ConfigError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None
        return JSONResponse(config_payload())

    @app.post("/api/config", dependencies=[*local, Depends(require_token)])
    def config_set(payload: ConfigUpdate) -> JSONResponse:
        try:
            value = set_value(settings, payload.path, payload.value)
        except KeyError:
            raise HTTPException(status_code=404, detail=f"未知配置项：{payload.path}") from None
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None
        saved = save_settings(settings)
        return JSONResponse(
            {"path": payload.path, "value": value, "saved": str(saved)}
        )

    @app.get("/api/doctor", dependencies=local)
    def doctor() -> JSONResponse:
        from ..doctor import run_checks

        checks = run_checks(settings, store)
        return JSONResponse(
            {
                "checks": [check.to_dict() for check in checks],
                "ok": all(check.ok for check in checks),
            }
        )

    @app.get("/api/health", dependencies=local)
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

    return app


def _log_auto_progress(event: Any) -> None:
    if getattr(event, "kind", "") == "auto-progress":
        logger.info("%s", event.message)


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
        task = store.get_task(task_id)
        if task is None:
            raise PipelineError("任务不存在")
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
    import uvicorn

    host = PANEL_HOST
    listen_port = port or settings.panel.port
    should_open = settings.panel.auto_open if open_browser is None else open_browser
    url = f"http://{host}:{listen_port}/"

    app = create_app(settings, store)
    if should_open:
        threading.Timer(1.2, lambda: webbrowser.open(url)).start()
    uvicorn.run(app, host=host, port=listen_port, log_level="warning")
