"""Bounded shared scheduling, failed starts, panel binding and recovery entries."""

import socket
import threading
import time
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient
from support import MediaServer
from typer.testing import CliRunner

from vcatcher import cli as cli_module
from vcatcher.cli import app as cli_app
from vcatcher.config import load_settings
from vcatcher.download.auto import AutoDownloader
from vcatcher.models import MediaKind, MediaTask, TaskStatus
from vcatcher.panel import app as panel_module
from vcatcher.panel import create_app, serve
from vcatcher.store import Store

TOKEN = "test-token"  # noqa: S105 - throwaway test value
AUTH = {"X-Vcatcher-Token": TOKEN}


def _add_task(store, url: str, **kwargs: object) -> MediaTask:
    task = MediaTask.create(url, kwargs.pop("kind", MediaKind.MP4), **kwargs)
    store.upsert_task(task)
    return task


def _wait_job(client: TestClient, task_id: str, timeout: float = 15.0) -> dict:
    deadline = time.monotonic() + timeout
    job = None
    while time.monotonic() < deadline:
        job = client.get(f"/api/tasks/{task_id}").json()["job"]
        if job is not None and job["status"] not in {"queued", "running"}:
            return job
        time.sleep(0.05)
    raise AssertionError(f"job {task_id} did not finish: {job}")


def _install_flaky_scheduler_threads(monkeypatch, predicate) -> list[str]:
    """Fail selected scheduler starts without breaking TestClient's own threads."""
    import vcatcher.download.scheduler as scheduler_module

    real_thread = threading.Thread
    attempted: list[str] = []

    class FlakyThread:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            self.name = str(kwargs.get("name") or "")
            self.inner = real_thread(*args, **kwargs)

        def start(self) -> None:
            attempted.append(self.name)
            if predicate(self.name):
                raise RuntimeError("cannot start new thread")
            self.inner.start()

    monkeypatch.setattr(scheduler_module, "threading", SimpleNamespace(Thread=FlakyThread))
    return attempted


def test_start_download_failure_releases_claim_and_can_be_retried(store, settings, monkeypatch) -> None:
    client = TestClient(create_app(settings, store, token=TOKEN))
    with MediaServer() as server:
        server.state.add("/retry.mp4", b"0123456789" * 16)
        task = _add_task(store, server.url("/retry.mp4"), title="重试")
        attempted = _install_flaky_scheduler_threads(monkeypatch, lambda name: name.endswith(task.id))
        failed = client.post(f"/api/tasks/{task.id}/download", headers=AUTH)
        assert failed.status_code == 500
        assert "无法启动下载线程" in failed.json()["detail"]
        app = client.app
        assert app.state.jobs.running() == {}  # type: ignore[attr-defined]
        assert app.state.jobs.get(task.id).status == "failed"  # type: ignore[attr-defined]
        assert len(attempted) == 1
        assert client.delete(f"/api/tasks/{task.id}", headers=AUTH).status_code == 200


def test_retry_after_start_failure_succeeds(store, settings, monkeypatch, media_assets) -> None:
    client = TestClient(create_app(settings, store, token=TOKEN))
    with MediaServer() as server:
        payload = media_assets.clip.read_bytes()
        server.state.add("/retry2.mp4", payload)
        task = _add_task(store, server.url("/retry2.mp4"), title="重试成功")
        attempts: list[str] = []
        real_thread = threading.Thread

        class FlakyThread:
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                self.inner = real_thread(*args, **kwargs)

            def start(self) -> None:
                attempts.append("call")
                if len(attempts) == 1:
                    raise RuntimeError("cannot start new thread")
                self.inner.start()

        import vcatcher.download.scheduler as scheduler_module

        monkeypatch.setattr(scheduler_module, "threading", SimpleNamespace(Thread=FlakyThread))
        first = client.post(f"/api/tasks/{task.id}/download", headers=AUTH)
        assert first.status_code == 500
        second = client.post(f"/api/tasks/{task.id}/download", headers=AUTH)
        assert second.status_code == 202, second.text
        job = _wait_job(client, task.id)
        assert job["status"] == "completed", job
        assert store.get_task(task.id).status is TaskStatus.COMPLETED  # type: ignore[union-attr]


def test_pending_start_failure_is_reported_and_others_still_start(store, settings, monkeypatch) -> None:
    client = TestClient(create_app(settings, store, token=TOKEN))
    first = _add_task(store, "https://site.example/first.mp4", title="first", status=TaskStatus.READY)
    second = _add_task(store, "https://site.example/second.mp4", title="second", status=TaskStatus.READY)
    started_ids: list[str] = []

    def fake_run(app, task_id, *_args: Any) -> None:
        started_ids.append(task_id)
        app.state.jobs.finish(task_id, "completed", "ok")

    monkeypatch.setattr(panel_module, "_run_job", fake_run)
    _install_flaky_scheduler_threads(monkeypatch, lambda name: name.endswith(first.id))
    response = client.post("/api/download/pending", headers=AUTH)
    assert response.status_code == 202
    body = response.json()
    assert body["failed"] and body["failed"][0]["id"] == first.id
    assert body["started"] == [second.id]
    _wait_job(client, second.id)
    assert started_ids == [second.id]
    assert client.app.state.jobs.get(first.id).status == "failed"  # type: ignore[attr-defined]


def test_concurrency_limit_queues_second_panel_job_and_runs_in_order(store, settings, monkeypatch) -> None:
    settings.download.concurrency = 1
    client = TestClient(create_app(settings, store, token=TOKEN))
    first = _add_task(store, "https://site.example/one.mp4", title="one", status=TaskStatus.READY)
    second = _add_task(store, "https://site.example/two.mp4", title="two", status=TaskStatus.READY)
    release = threading.Event()
    started_ids: list[str] = []
    first_started = threading.Event()

    def fake_run(app, task_id, *_args: Any) -> None:
        started_ids.append(task_id)
        if task_id == first.id:
            first_started.set()
        release.wait(5)
        app.state.jobs.finish(task_id, "completed", "ok")

    monkeypatch.setattr(panel_module, "_run_job", fake_run)
    one = client.post(f"/api/tasks/{first.id}/download", headers=AUTH)
    assert one.status_code == 202 and one.json()["job"]["status"] == "running"
    assert first_started.wait(2)
    two = client.post(f"/api/tasks/{second.id}/download", headers=AUTH)
    assert two.status_code == 202
    assert two.json()["job"]["status"] == "queued"
    assert started_ids == [first.id]
    assert set(client.app.state.jobs.running()) == {first.id, second.id}  # type: ignore[attr-defined]
    # Queued tasks are protected from delete/clean just like running ones.
    assert client.delete(f"/api/tasks/{second.id}", headers=AUTH).status_code == 409

    release.set()
    assert _wait_job(client, second.id)["status"] == "completed"
    assert started_ids == [first.id, second.id]


def test_auto_and_panel_share_concurrency_limit(store, settings, monkeypatch) -> None:
    settings.download.concurrency = 1
    client = TestClient(create_app(settings, store, token=TOKEN))
    panel_task = _add_task(store, "https://site.example/panel.mp4", status=TaskStatus.READY)
    auto_task = _add_task(
        store,
        "https://site.example/auto.mp4",
        page_url="https://site.example/auto-page",
        size_bytes=4 * 1024 * 1024,
    )
    release = threading.Event()
    started: list[str] = []
    panel_started = threading.Event()
    auto_runs: list[str] = []

    def fake_panel_run(app, task_id, *_args: Any) -> None:
        started.append(task_id)
        panel_started.set()
        release.wait(5)
        app.state.jobs.finish(task_id, "completed", "ok")

    class FakePipeline:
        def __init__(self, _store, _settings, on_progress=None) -> None:
            pass

        def run(self, fresh):
            auto_runs.append(fresh.id)
            return SimpleNamespace(task=fresh, output=None)

    monkeypatch.setattr(panel_module, "_run_job", fake_panel_run)
    monkeypatch.setattr("vcatcher.download.auto.TaskPipeline", FakePipeline)
    auto = AutoDownloader(store, settings, settle=0.0)
    assert auto._scheduler is client.app.state.scheduler  # type: ignore[attr-defined]
    assert client.post(f"/api/tasks/{panel_task.id}/download", headers=AUTH).status_code == 202
    assert panel_started.wait(2)
    auto.offer(store.get_task(auto_task.id))
    auto.tick()
    time.sleep(0.1)
    assert auto_runs == [] and auto.active
    release.set()
    assert auto.finish(timeout=5) == 0
    assert auto_runs == [auto_task.id]
    assert started == [panel_task.id]


def test_create_app_recovers_orphaned_active_tasks(store, settings) -> None:
    task = _add_task(store, "https://site.example/orphan.mp4", status=TaskStatus.READY)
    store.update_status(task.id, TaskStatus.DOWNLOADING)
    create_app(settings, store, token=TOKEN)
    recovered = store.get_task(task.id)
    assert recovered is not None and recovered.status is TaskStatus.READY
    assert "中断" in recovered.error


def test_arm_is_rejected_while_session_is_draining(store, settings) -> None:
    app = create_app(settings, store, token=TOKEN)
    app.state.capture = SimpleNamespace(running=True, draining=True, begin_capture=lambda: False)
    response = TestClient(app).post("/api/capture/arm", headers=AUTH)
    assert response.status_code == 409


def test_cli_download_pending_recovers_stale_task_before_selecting(home, monkeypatch) -> None:  # noqa: ARG001
    settings = load_settings()
    store = Store(settings.db_path)
    task = _add_task(store, "https://site.example/stale.mp4", status=TaskStatus.READY)
    store.update_status(task.id, TaskStatus.DOWNLOADING)
    chosen: list[str] = []
    monkeypatch.setattr(cli_module, "_download_one", lambda _s, _cfg, item, _options: chosen.append(item.id))
    result = CliRunner().invoke(cli_app, ["download", "--all"])
    assert result.exit_code == 0, result.output
    assert chosen == [task.id]
    assert store.get_task(task.id).status is TaskStatus.READY  # type: ignore[union-attr]


def test_serve_bind_failure_does_not_open_browser(store, settings, monkeypatch) -> None:
    held = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    held.bind(("127.0.0.1", 0))
    held.listen(1)
    port = held.getsockname()[1]
    opened: list[str] = []
    monkeypatch.setattr(panel_module.webbrowser, "open", opened.append)
    try:
        with pytest.raises(OSError, match=r".+"):
            serve(settings, store, port=port, open_browser=True)
    finally:
        held.close()
    assert opened == []


def test_open_when_started_waits_for_server_started(monkeypatch) -> None:
    opened: list[str] = []
    monkeypatch.setattr(panel_module.webbrowser, "open", opened.append)
    server = SimpleNamespace(started=False, should_exit=False)
    worker = threading.Thread(target=panel_module._open_when_started, args=(server, "http://localhost:1/"))
    worker.start()
    time.sleep(0.12)
    assert opened == []
    server.started = True
    worker.join(timeout=2)
    assert opened == ["http://localhost:1/"]

    server.should_exit = True
    opened.clear()
    panel_module._open_when_started(server, "http://localhost:1/", timeout=0.2)
    assert opened == []
