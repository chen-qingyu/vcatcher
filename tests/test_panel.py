"""Panel API tests (no real server, no browser)."""

import re
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from support import Assets, MediaServer, StaticServer, available_channel

from vcatcher.models import MediaKind, MediaTask, TaskStatus
from vcatcher.panel import JobRegistry, JobState, create_app

TOKEN = "test-token"  # noqa: S105 - a throwaway value, not a real credential
AUTH = {"X-Vcatcher-Token": TOKEN}

CAPTURE_PAGE = """<!doctype html><meta charset="utf-8"><title>面板捕获页</title>
<body><script>
setInterval(async () => {
  if (window.__sampleStarted) return;
  try {
    const response = await fetch("go", {cache: "no-store"});
    if (!response.ok || window.__sampleStarted) return;
    window.__sampleStarted = true;
    const video = document.createElement("video");
    video.src = "sample.mp4";
    video.muted = true;
    video.autoplay = true;
    document.body.append(video);
  } catch (error) {}
}, 100);
</script></body>"""


@pytest.fixture
def client(settings, store):
    app = create_app(settings, store, token=TOKEN)
    return TestClient(app)


def add_task(store, url: str = "https://cdn.example/a.mp4", **kwargs: object) -> MediaTask:
    task = MediaTask.create(url, kwargs.pop("kind", MediaKind.MP4), **kwargs)
    store.upsert_task(task)
    return task


def wait_for_job(client: TestClient, task_id: str, timeout: float = 60.0) -> dict:
    """Poll /api/tasks/<id> until the background job leaves "running"."""
    deadline = time.monotonic() + timeout
    job = None
    while time.monotonic() < deadline:
        job = client.get(f"/api/tasks/{task_id}").json()["job"]
        if job and job["status"] != "running":
            return job
        time.sleep(0.2)
    raise AssertionError(f"任务 {task_id} 未在 {timeout:.0f}s 内结束：{job}")


def wait_for_capture(client: TestClient, predicate, timeout: float = 30.0) -> dict:
    """Poll the capture snapshot until a synchronized condition is true."""
    deadline = time.monotonic() + timeout
    snapshot: dict | None = None
    while time.monotonic() < deadline:
        snapshot = client.get("/api/capture").json()["capture"]
        if predicate(snapshot):
            return snapshot
        time.sleep(0.05)
    raise AssertionError(f"捕获会话未在 {timeout:.0f}s 内达到条件：{snapshot}")


def test_index_embeds_token(client: TestClient) -> None:
    response = client.get("/")
    assert response.status_code == 200
    assert TOKEN in response.text
    assert "__VCATCHER_TOKEN__" not in response.text
    assert response.headers["cache-control"] == "no-store"
    assert '<div id="root"></div>' in response.text

    paths = re.findall(r'(?:src|href)="(/assets/[^"]+)"', response.text)
    assert paths
    for path in paths:
        asset = client.get(path)
        assert asset.status_code == 200
        assert asset.content
        assert asset.headers["cache-control"] == "public, max-age=31536000, immutable"


def test_built_assets_are_local_only(client: TestClient) -> None:
    html = client.get("/").text
    asset_path = re.search(r'src="(/assets/[^"]+\.js)"', html)
    assert asset_path
    assert client.get(asset_path.group(1), headers={"Host": "evil.example:8765"}).status_code == 403


def test_built_assets_cannot_escape_the_bundle(client: TestClient) -> None:
    for path in (
        "/assets/%2e%2e/app.py",
        "/assets/..%2fapp.py",
        "/assets/%2e%2e%2f%2e%2e%2fapp.py",
        "/assets/C:%5cWindows%5cwin.ini",
        "/assets/not-there.js",
    ):
        assert client.get(path).status_code == 404


def test_foreign_host_header_is_rejected_for_reads_and_writes(client: TestClient, store) -> None:
    task = add_task(store, "https://cdn.example/host-test.mp4")
    evil = {"Host": "evil.example:8765"}

    assert client.get("/", headers=evil).status_code == 403
    assert client.get("/api/tasks", headers=evil).status_code == 403
    assert client.delete(f"/api/tasks/{task.id}", headers={**AUTH, **evil}).status_code == 403
    assert store.get_task(task.id) is not None

    local = {"Host": "127.0.0.1:8765"}
    assert client.get("/", headers=local).status_code == 200
    assert client.get("/api/tasks", headers=local).status_code == 200


def test_non_ascii_token_is_rejected_without_server_error(client: TestClient) -> None:
    response = client.post(
        "/api/config",
        headers={b"X-Vcatcher-Token": "无效令牌".encode()},
        json={"path": "panel.port", "value": "8765"},
    )
    assert response.status_code == 403


def test_task_list_and_counts(client: TestClient, store) -> None:
    first = add_task(store, "https://cdn.example/a.mp4", title="视频 A")
    second = add_task(store, "https://cdn.example/b.m3u8", kind=MediaKind.HLS, title="视频 B")
    store.update_status(second.id, TaskStatus.READY)

    payload = client.get("/api/tasks").json()
    ids = [task["id"] for task in payload["tasks"]]
    assert set(ids) == {first.id, second.id}
    assert payload["counts"] == {"discovered": 1, "ready": 1}
    assert payload["output_dir"].endswith("downloads")
    assert payload["filter"] == {"min_seconds": 60.0, "min_size_mb": 3.0}

    entry = next(task for task in payload["tasks"] if task["id"] == second.id)
    assert entry["kind"] == "hls"
    assert entry["title"] == "视频 B"
    assert entry["downloadable"] is True


def test_task_list_shows_auto_download_progress(client: TestClient, store) -> None:
    task = add_task(store, "https://cdn.example/v.m3u8", kind=MediaKind.HLS, title="自动下载中")

    class Capture:
        running = True

        def auto_progress(self) -> dict:
            return {
                task.id: {
                    "task_id": task.id,
                    "status": "running",
                    "message": "120/890 分片",
                    "completed": 120,
                    "total": 890,
                    "bytes_done": 12_345,
                    "bytes_total": None,
                }
            }

    client.app.state.capture = Capture()  # type: ignore[attr-defined]

    entry = next(item for item in client.get("/api/tasks").json()["tasks"] if item["id"] == task.id)
    assert entry["job"]["completed"] == 120
    assert entry["job"]["total"] == 890

    detail = client.get(f"/api/tasks/{task.id}").json()
    assert detail["job"]["message"] == "120/890 分片"


def test_task_list_filters_by_kind_and_status(client: TestClient, store) -> None:
    add_task(store, "https://cdn.example/v.m3u8", kind=MediaKind.HLS, title="HLS")
    add_task(store, "https://cdn.example/v.mp4", kind=MediaKind.MP4, title="MP4")

    kinds = {task["kind"] for task in client.get("/api/tasks", params={"kind": "hls"}).json()["tasks"]}
    assert kinds == {"hls"}
    assert client.get("/api/tasks", params={"status": "nope"}).status_code == 400


def test_detail_returns_logs(client: TestClient, store) -> None:
    task = add_task(store, "https://cdn.example/c.mp4", title="详情")
    store.add_log(task.id, "识别到 mp4 媒体")

    payload = client.get(f"/api/tasks/{task.id[:6]}").json()
    assert payload["task"]["id"] == task.id
    assert payload["logs"][0]["message"] == "识别到 mp4 媒体"
    assert payload["job"] is None


def test_missing_task_is_404(client: TestClient) -> None:
    assert client.get("/api/tasks/deadbeef").status_code == 404
    assert client.post("/api/tasks/deadbeef/download", headers=AUTH).status_code == 404


def test_ambiguous_prefix_is_409(client: TestClient, store, monkeypatch) -> None:
    add_task(store, "https://cdn.example/x.mp4")
    add_task(store, "https://cdn.example/y.mp4")
    monkeypatch.setattr(
        "vcatcher.store.Store.find_by_prefix",
        lambda self, _prefix, _limit=5: self.list_tasks(limit=2),
    )
    response = client.get("/api/tasks/a")
    assert response.status_code == 409


@pytest.mark.parametrize("headers", [{}, {"X-Vcatcher-Token": "wrong"}])
def test_mutations_require_token(client: TestClient, store, headers) -> None:
    task = add_task(store, "https://cdn.example/d.mp4")
    assert client.post(f"/api/tasks/{task.id}/download", headers=headers).status_code == 403
    assert client.delete(f"/api/tasks/{task.id}", headers=headers).status_code == 403


def test_non_local_client_is_rejected(settings, store) -> None:
    app = create_app(settings, store, token=TOKEN)
    remote = TestClient(app, client=("203.0.113.9", 5000))
    assert remote.get("/").status_code == 403
    assert remote.get("/api/tasks").status_code == 403


def test_blob_task_cannot_be_downloaded(client: TestClient, store) -> None:
    task = add_task(
        store,
        "blob:https://site/abc",
        kind=MediaKind.BLOB,
        source="mse",
        status=TaskStatus.SKIPPED,
        error="MSE 流没有可直接下载的地址",
        extra={"downloadable": False},
    )
    response = client.post(f"/api/tasks/{task.id}/download", headers=AUTH)
    assert response.status_code == 400
    assert "MSE" in response.json()["detail"]


def test_duplicate_download_is_conflict(client: TestClient, store) -> None:
    task = add_task(store, "https://cdn.example/e.mp4")
    app = client.app  # type: ignore[attr-defined]
    jobs: JobRegistry = app.state.jobs
    jobs._jobs[task.id] = JobState(task_id=task.id, status="running")

    assert client.post(f"/api/tasks/{task.id}/download", headers=AUTH).status_code == 409
    assert client.delete(f"/api/tasks/{task.id}", headers=AUTH).status_code == 409


def test_delete_removes_task(client: TestClient, store) -> None:
    task = add_task(store, "https://cdn.example/f.mp4")
    assert client.delete(f"/api/tasks/{task.id}", headers=AUTH).json() == {"deleted": True}
    assert store.get_task(task.id) is None


def test_bulk_delete_skips_running_and_missing(client: TestClient, store) -> None:
    first = add_task(store, "https://cdn.example/b1.mp4")
    second = add_task(store, "https://cdn.example/b2.m3u8", kind=MediaKind.HLS)
    running = add_task(store, "https://cdn.example/b3.mp4")
    app = client.app  # type: ignore[attr-defined]
    jobs: JobRegistry = app.state.jobs
    jobs._jobs[running.id] = JobState(task_id=running.id, status="running")

    assert client.post("/api/tasks/delete", json={"ids": [first.id]}).status_code == 403
    assert client.post("/api/tasks/delete", headers=AUTH, json={"ids": []}).status_code == 400

    payload = client.post(
        "/api/tasks/delete",
        headers=AUTH,
        json={"ids": [first.id, second.id, running.id, "deadbeef"]},
    ).json()
    assert set(payload["deleted"]) == {first.id, second.id}
    assert {item["id"] for item in payload["skipped"]} == {running.id, "deadbeef"}
    assert store.get_task(first.id) is None
    assert store.get_task(second.id) is None
    assert store.get_task(running.id) is not None


def test_delete_skips_auto_downloading_tasks(client: TestClient, store) -> None:
    task = add_task(store, "https://cdn.example/in-flight.m3u8", kind=MediaKind.HLS)
    store.update_status(task.id, TaskStatus.DOWNLOADING)

    # Auto downloads never register a panel job; the task status is the guard.
    assert client.delete(f"/api/tasks/{task.id}", headers=AUTH).status_code == 409
    payload = client.post("/api/tasks/delete", headers=AUTH, json={"ids": [task.id]}).json()
    assert payload["deleted"] == []
    assert payload["skipped"][0]["reason"] == "正在下载中"
    assert store.get_task(task.id) is not None


def test_download_job_completes(client: TestClient, store, media_assets: Assets) -> None:
    payload = media_assets.clip.read_bytes()
    with MediaServer() as server:
        server.state.add("/v/panel.mp4", payload)
        task = add_task(store, server.url("/v/panel.mp4"), title="面板下载")
        response = client.post(f"/api/tasks/{task.id}/download", headers=AUTH)
        assert response.status_code == 202
        assert response.json()["job"]["status"] == "running"
        job = wait_for_job(client, task.id)

    assert job["status"] == "completed", job
    stored = store.get_task(task.id)
    assert stored is not None
    assert stored.status is TaskStatus.COMPLETED
    assert Path(stored.output_path).read_bytes() == payload

    entry = next(item for item in client.get("/api/tasks").json()["tasks"] if item["id"] == task.id)
    assert entry["job"]["status"] == "completed"
    assert entry["status"] == "completed"


def test_download_job_reports_failure(client: TestClient, store) -> None:
    with MediaServer() as server:
        task = add_task(store, server.url("/v/gone.mp4"), title="失败任务")
        assert client.post(f"/api/tasks/{task.id}/download", headers=AUTH).status_code == 202
        job = wait_for_job(client, task.id)

    assert job["status"] == "failed"
    assert "404" in job["message"] or "HTTP" in job["message"]
    stored = store.get_task(task.id)
    assert stored is not None and stored.status is TaskStatus.FAILED


def test_download_honours_output_dir(client: TestClient, media_assets: Assets, store, tmp_path: Path) -> None:
    payload = media_assets.clip.read_bytes()
    target = tmp_path / "custom-out"
    with MediaServer() as server:
        server.state.add("/v/opt.mp4", payload)
        task = add_task(store, server.url("/v/opt.mp4"), title="自定义目录")
        response = client.post(
            f"/api/tasks/{task.id}/download",
            headers=AUTH,
            params={"output_dir": str(target), "keep_segments": "false"},
        )
        assert response.status_code == 202
        job = wait_for_job(client, task.id)

    assert job["status"] == "completed", job
    assert (target / "自定义目录.mp4").exists()


def test_download_pending_queues_waiting_tasks(client: TestClient, media_assets: Assets, store) -> None:
    payload = media_assets.clip.read_bytes()
    with MediaServer() as server:
        server.state.add("/v/a.mp4", payload)
        server.state.add("/v/b.mp4", payload)
        ready = add_task(store, server.url("/v/a.mp4"), title="待下载 A", status=TaskStatus.READY)
        failed = add_task(store, server.url("/v/b.mp4"), title="重试 B", status=TaskStatus.FAILED)
        done = add_task(store, server.url("/v/c.mp4"), title="已完成 C", status=TaskStatus.COMPLETED)

        response = client.post("/api/download/pending", headers=AUTH)
        assert response.status_code == 202
        started = response.json()["started"]
        assert set(started) == {ready.id, failed.id}
        assert done.id not in started

        for task_id in started:
            assert wait_for_job(client, task_id)["status"] == "completed"


def test_capture_rejects_bad_url_and_double_start(client: TestClient) -> None:
    bad = client.post("/api/capture", headers=AUTH, json={"url": "file:///etc/passwd"})
    assert bad.status_code == 400
    assert "http" in bad.json()["detail"]

    no_token = client.post("/api/capture", json={"url": "https://example.com/watch"})
    assert no_token.status_code == 403

    assert client.post("/api/capture/stop", headers=AUTH).json() == {"stopped": False}
    assert client.post("/api/capture/arm", headers=AUTH).status_code == 409
    assert client.get("/api/capture").json()["capture"] is None


@pytest.mark.skipif(available_channel() is None, reason="没有可用的浏览器")
def test_capture_session_opens_browser_then_arms(client: TestClient, tmp_path: Path) -> None:
    root = tmp_path / "site"
    root.mkdir()
    (root / "sample.mp4").write_bytes(b"\x00" * 256)
    (root / "index.html").write_text(CAPTURE_PAGE, encoding="utf-8")

    with StaticServer(root) as site:
        payload = {
            "url": site.url() + "index.html",
            "headless": True,
            "use_proxy": False,
            "seconds": 30,
            "open_only": True,
        }
        started = client.post("/api/capture", headers=AUTH, json=payload)
        assert started.status_code == 202, started.text
        assert started.json()["capture"]["state"] == "running"
        assert started.json()["capture"]["armed"] is False

        # A second session must not start while the first is alive.
        assert client.post("/api/capture", headers=AUTH, json=payload).status_code == 409

        # Browser only: wait for the page to be ready, but do not signal the
        # page to request media until the session has armed its sniffers.
        snapshot = wait_for_capture(
            client, lambda current: any("浏览器已打开" in e["message"] for e in current["events"])
        )
        assert snapshot["armed"] is False
        assert snapshot["task_ids"] == []
        assert any("浏览器已打开" in event["message"] for event in snapshot["events"])

        armed = client.post("/api/capture/arm", headers=AUTH)
        assert armed.status_code == 200, armed.text
        assert armed.json()["capture"]["armed"] is True

        # "已开始识别" is emitted only after the CDP sniffer is attached.
        snapshot = wait_for_capture(
            client,
            lambda current: any("已开始识别" in e["message"] for e in current["events"]),
            timeout=15.0,
        )
        assert any("已开始识别" in event["message"] for event in snapshot["events"])
        (root / "go").write_text("1", encoding="utf-8")

        snapshot = wait_for_capture(client, lambda current: bool(current["task_ids"]), timeout=60.0)

        assert snapshot["armed"] is True
        assert snapshot["task_ids"], snapshot["events"]
        assert any(event["kind"] == "task" for event in snapshot["events"])
        assert client.get("/api/health").json()["capturing"] is True
        assert client.post("/api/capture/stop", headers=AUTH).json() == {"stopped": True}

        snapshot = wait_for_capture(client, lambda current: current["state"] != "running", timeout=60.0)

    assert snapshot is not None
    assert snapshot["state"] == "finished"
    assert snapshot["events"][-1]["kind"] == "done"
    assert client.get("/api/health").json()["capturing"] is False
    # Arming a finished session is refused instead of silently doing nothing.
    assert client.post("/api/capture/arm", headers=AUTH).status_code == 409


def test_clean_preview_and_apply(client: TestClient, settings, store) -> None:
    work = settings.home / "work"
    orphan = work / "orphan0002" / "video"
    orphan.mkdir(parents=True)
    (orphan / "00000.ts").write_bytes(b"\x00" * 256)

    completed = add_task(store, "https://site.example/done.mp4", status=TaskStatus.COMPLETED)
    kept = work / completed.id / "video"
    kept.mkdir(parents=True)
    (kept / "00000.ts").write_bytes(b"\x00" * 128)

    preview = client.get("/api/clean").json()
    assert [entry["id"] for entry in preview["remove"]] == ["orphan0002"]
    assert preview["total_bytes"] == 256
    assert str(work) in preview["work_root"]

    assert client.post("/api/clean", json={"everything": True}).status_code == 403
    applied = client.post("/api/clean", headers=AUTH, json={}).json()
    assert [entry["id"] for entry in applied["removed"]] == ["orphan0002"]
    assert not (work / "orphan0002").exists()
    assert kept.exists()

    wider = client.post("/api/clean", headers=AUTH, json={"completed": True}).json()
    assert [entry["id"] for entry in wider["removed"]] == [completed.id]


def test_config_get_and_set(client: TestClient, settings) -> None:
    payload = client.get("/api/config").json()
    assert payload["values"]["download.concurrency"]["type"] == "int"
    assert payload["values"]["download.concurrency"]["value"] == 4
    assert payload["values"]["download.concurrency"]["help"]
    assert payload["values"]["capture.proxy.enabled"]["value"] is False
    assert payload["paths"]["home"] == str(settings.home)

    saved = client.post("/api/config", headers=AUTH, json={"path": "download.concurrency", "value": "9"})
    assert saved.status_code == 200
    assert saved.json()["value"] == 9
    assert settings.download.concurrency == 9
    assert (settings.home / "config.toml").exists()

    unknown = client.post("/api/config", headers=AUTH, json={"path": "nope.nope", "value": "1"})
    assert unknown.status_code == 404
    assert (
        client.post(
            "/api/config", headers=AUTH, json={"path": "download.concurrency", "value": "many"}
        ).status_code
        == 400
    )
    group = client.post("/api/config", headers=AUTH, json={"path": "capture.proxy", "value": "nope"})
    assert group.status_code == 400
    assert settings.capture.proxy.enabled is False
    assert client.get("/api/config").status_code == 200
    assert (
        client.post("/api/config", headers=AUTH, json={"path": "panel.port", "value": "70000"}).status_code
        == 400
    )
    assert settings.panel.port == 8765


def test_config_reload_rereads_the_file(client: TestClient, settings) -> None:
    assert client.post("/api/config/reload", json={}).status_code == 403

    (settings.home / "config.toml").write_text(
        "[download]\nconcurrency = 7\n\n[capture]\nheadless = true\n", encoding="utf-8"
    )
    assert client.get("/api/config").json()["values"]["download.concurrency"]["value"] == 4

    payload = client.post("/api/config/reload", headers=AUTH).json()
    assert payload["values"]["download.concurrency"]["value"] == 7
    assert payload["values"]["capture.headless"]["value"] is True
    assert settings.download.concurrency == 7
    assert settings.capture.headless is True

    # A broken file is reported and leaves the running values untouched.
    (settings.home / "config.toml").write_text("[download]\nconcurrency = 'many'\n", "utf-8")
    broken = client.post("/api/config/reload", headers=AUTH)
    assert broken.status_code == 400
    assert "download.concurrency" in broken.json()["detail"]
    assert settings.download.concurrency == 7


def test_doctor_endpoint(client: TestClient) -> None:
    payload = client.get("/api/doctor").json()
    names = [check["name"] for check in payload["checks"]]
    assert "Python" in names
    assert "任务库" in names
    assert isinstance(payload["ok"], bool)


def test_open_output_needs_a_file(client: TestClient, store) -> None:
    task = add_task(store, "https://cdn.example/none.mp4")
    assert client.post(f"/api/tasks/{task.id}/open", headers=AUTH).status_code == 404


def test_reveal_prefers_the_file_then_the_output_dir(
    client: TestClient, settings, store, monkeypatch
) -> None:
    calls: list[tuple[Path, bool]] = []
    monkeypatch.setattr(
        "vcatcher.panel.app.reveal_path",
        lambda target, *, select: calls.append((Path(target), select)),
    )

    settings.output_dir.mkdir(parents=True, exist_ok=True)
    produced = settings.output_dir / "成品.mp4"
    produced.write_bytes(b"x" * 16)
    task = add_task(store, "https://cdn.example/reveal.mp4", status=TaskStatus.COMPLETED)
    task.output_path = str(produced)
    store.save_task(task)

    payload = client.post(f"/api/tasks/{task.id}/reveal", headers=AUTH).json()
    assert payload["folder"] == str(produced.parent)
    assert calls[-1] == (produced, True)

    # A task without an output file falls back to the output directory.
    other = add_task(store, "https://cdn.example/plain.mp4")
    fallback = client.post(f"/api/tasks/{other.id}/reveal", headers=AUTH).json()
    assert fallback["revealed"] == str(settings.output_dir)
    assert calls[-1] == (settings.output_dir, False)

    assert client.post(f"/api/tasks/{task.id}/reveal", json={}).status_code == 403


def test_open_output_dir_endpoint(client: TestClient, settings, monkeypatch) -> None:
    calls: list[tuple[Path, bool]] = []
    monkeypatch.setattr(
        "vcatcher.panel.app.reveal_path",
        lambda target, *, select: calls.append((Path(target), select)),
    )
    folder = settings.output_dir
    payload = client.post("/api/open/output-dir", headers=AUTH).json()
    assert payload["revealed"] == str(folder)
    assert folder.is_dir()
    assert calls[-1] == (folder, False)
