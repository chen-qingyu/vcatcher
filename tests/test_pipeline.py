"""End-to-end pipeline tests: download → merge → verify, against a local server."""

import shutil
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from support import Assets, MediaServer

from vcatcher.download import pipeline as pipeline_module
from vcatcher.download.auto import AutoDownloader, _qualifies
from vcatcher.download.cleanup import apply_plan, build_plan
from vcatcher.download.ffmpeg import (
    FFmpegError,
    _needs_byte_concat,
    _run_ffmpeg,
    _write_concat_list,
    concat_demuxer,
    find_ffmpeg,
    join_fragments,
    mux,
    probe,
    remux,
)
from vcatcher.download.pipeline import (
    PipelineError,
    TaskPipeline,
    _safe_filename,
    recover_interrupted_tasks,
)
from vcatcher.download.progress import ProgressEvent
from vcatcher.models import MediaKind, MediaTask, Segment, TaskStatus

FFMPEG = shutil.which("ffmpeg") or ""
pytestmark = pytest.mark.skipif(not FFMPEG, reason="ffmpeg 未安装")


@pytest.fixture
def server():
    with MediaServer() as instance:
        yield instance


@pytest.fixture
def settings(settings, monkeypatch):
    # Timing constants are fixed; shrink the retry delay so failures stay fast.
    monkeypatch.setattr("vcatcher.download.client.RETRY_BACKOFF", 0.0)
    return settings


def make_task(url: str, kind: MediaKind, **kwargs: object) -> MediaTask:
    kwargs.setdefault("title", "测试 视频")
    return MediaTask.create(url, kind, **kwargs)


def test_a_second_run_of_the_same_task_is_refused(media_assets: Assets, server, settings, store) -> None:
    server.state.add("/v/clip.mp4", media_assets.clip.read_bytes())
    task = make_task(server.url("/v/clip.mp4"), MediaKind.MP4)
    store.upsert_task(task)

    with (
        pipeline_module._task_lock(task.id, settings.home / "locks"),
        pytest.raises(PipelineError) as info,
    ):
        TaskPipeline(store, settings).run(task)
    assert "正在下载中" in str(info.value)

    # The lock is released on the way out, so the task can be downloaded now.
    outcome = TaskPipeline(store, settings).run(task)
    assert outcome.output is not None and outcome.output.exists()


def test_direct_mp4_is_saved_and_probed(media_assets: Assets, server, settings, store) -> None:
    payload = media_assets.clip.read_bytes()
    server.state.add("/v/clip.mp4", payload)
    task = make_task(server.url("/v/clip.mp4"), MediaKind.MP4, headers={"user-agent": "UA/1"})
    store.upsert_task(task)

    outcome = TaskPipeline(store, settings).run(task)

    assert outcome.output is not None and outcome.output.exists()
    assert outcome.output.name == "测试 视频.mp4"
    assert outcome.output.read_bytes() == payload
    assert outcome.bytes == len(payload)

    stored = store.get_task(task.id)
    assert stored is not None
    assert stored.status is TaskStatus.COMPLETED
    assert stored.size_bytes == len(payload)
    assert stored.output_path == str(outcome.output)
    assert stored.extra["media_info"]["duration"] == pytest.approx(2.0, abs=0.4)

    messages = [entry["message"] for entry in store.logs(task.id)]
    assert any("完成" in message for message in messages)


def test_aes128_segments_are_decrypted_before_merging(media_assets: Assets, server, settings, store) -> None:
    key = bytes.fromhex("00112233445566778899aabbccddeeff")
    iv = bytes.fromhex("0f0e0d0c0b0a09080706050403020100")
    server.state.add("/aes/key.bin", key)

    segments = []
    for index, path in enumerate(media_assets.ts_segments):
        payload = path.read_bytes()
        padding = 16 - len(payload) % 16
        encryptor = Cipher(algorithms.AES(key), modes.CBC(iv)).encryptor()
        encrypted = encryptor.update(payload + bytes([padding]) * padding) + encryptor.finalize()
        server.state.add(f"/aes/seg{index:03d}.ts", encrypted)
        segments.append(
            Segment(
                idx=index,
                url=server.url(f"/aes/seg{index:03d}.ts"),
                duration=1.0,
                key_uri=server.url("/aes/key.bin"),
                iv="0x" + iv.hex(),
                extra={"encryption": "AES-128", "key_uri": server.url("/aes/key.bin")},
            )
        )

    task = make_task(
        server.url("/aes/index.m3u8"),
        MediaKind.HLS,
        title="AES-128 加密流",
        segments=segments,
        extra={"hls": {"media_sequence": 0, "end_list": True}},
    )
    store.upsert_task(task)

    outcome = TaskPipeline(store, settings).run(task)

    assert outcome.output is not None and outcome.output.exists()
    info = probe(FFMPEG, outcome.output)
    assert info.duration == pytest.approx(2.0, abs=0.5)
    assert info.video_codec == "h264"
    # The key was fetched once and every segment decrypted on the way in.
    assert server.state.count("/aes/key.bin") == 1
    assert outcome.segments is not None and outcome.segments.decrypted == len(segments)


def test_hls_segments_are_merged_into_mp4(media_assets: Assets, server, settings, store) -> None:
    segments = []
    for index, path in enumerate(media_assets.ts_segments):
        server.state.add(f"/hls/seg{index:03d}.ts", path.read_bytes())
        segments.append(Segment(idx=index, url=server.url(f"/hls/seg{index:03d}.ts"), duration=1.0))
    assert len(segments) >= 2

    task = make_task(server.url("/hls/index.m3u8"), MediaKind.HLS, title="HLS 合并", segments=segments)
    store.upsert_task(task)

    outcome = TaskPipeline(store, settings).run(task)

    assert outcome.output is not None
    assert outcome.output.suffix == ".mp4"
    info = probe(FFMPEG, outcome.output)
    assert info.duration == pytest.approx(2.0, abs=0.5)
    assert info.video_codec == "h264"
    assert info.has_audio
    assert store.get_task(task.id).status is TaskStatus.COMPLETED  # type: ignore[union-attr]
    # keep_segments defaults to False: the workspace goes away after a merge.
    assert outcome.work_dir is None
    assert not (settings.work_dir / task.id).exists()


def test_init_map_range_is_forwarded_to_downloader() -> None:
    task = make_task(
        "https://cdn.example.com/index.m3u8",
        MediaKind.HLS,
        extra={"init_url": "https://cdn.example.com/media.mp4", "init_range": [100, 199]},
    )
    init = TaskPipeline._init_segment(task)
    assert init is not None
    assert init.byte_range == (100, 199)


def test_dash_like_video_plus_audio_is_muxed(media_assets: Assets, server, settings, store) -> None:
    video_segments = []
    for index, path in enumerate(media_assets.video_ts_segments):
        server.state.add(f"/dash/v{index}.ts", path.read_bytes())
        video_segments.append(Segment(idx=index, url=server.url(f"/dash/v{index}.ts")))

    server.state.add("/dash/audio.m4a", media_assets.audio_only.read_bytes())
    task = make_task(
        server.url("/dash/manifest.mpd"),
        MediaKind.DASH,
        title="DASH 音视频",
        segments=video_segments,
        extra={"audio": {"segments": [server.url("/dash/audio.m4a")], "init_url": None}},
    )
    store.upsert_task(task)

    outcome = TaskPipeline(store, settings).run(task)

    assert outcome.output is not None
    info = probe(FFMPEG, outcome.output)
    assert info.has_video and info.has_audio
    assert info.duration == pytest.approx(2.0, abs=0.5)


def test_missing_audio_is_filled_from_a_downloaded_sibling(
    media_assets: Assets, server, settings, store, tmp_path: Path
) -> None:
    video_url = server.url("/split/44278286061-1-100022.m4s")
    audio_url = server.url("/split/44278286061-1-30216.m4s")
    server.state.add("/split/44278286061-1-100022.m4s", media_assets.video_only.read_bytes())
    server.state.add("/split/44278286061-1-30216.m4s", media_assets.audio_only.read_bytes())

    page = "https://www.bilibili.com/video/BV1test/"
    audio_local = tmp_path / "already-downloaded.m4s"
    shutil.copy(media_assets.audio_only, audio_local)
    video = make_task(
        video_url,
        MediaKind.MP4,
        title="分离流",
        page_url=page,
        size_bytes=media_assets.video_only.stat().st_size,
    )
    audio = make_task(
        audio_url,
        MediaKind.MP4,
        title="分离流",
        page_url=page,
        status=TaskStatus.COMPLETED,
        output_path=str(audio_local),
        size_bytes=audio_local.stat().st_size,
    )
    store.upsert_task(video)
    store.upsert_task(audio)

    outcome = TaskPipeline(store, settings).run(video)

    assert outcome.output is not None
    info = probe(FFMPEG, outcome.output)
    assert info.has_video and info.has_audio
    # The sibling was already on disk: no second request for the audio track.
    assert server.state.count("/split/44278286061-1-30216.m4s") == 0
    merged = store.get_task(audio.id)
    assert merged is not None and merged.extra["merged_into"] == video.id


def test_missing_audio_downloads_one_sibling_and_skips_the_duplicate(
    media_assets: Assets, server, settings, store
) -> None:
    audio = media_assets.audio_only.read_bytes()
    server.state.add("/dup/44278286061-1-100022.m4s", media_assets.video_only.read_bytes())
    server.state.add("/dup/44278286061-1-30216.m4s", audio)
    server.state.add("/cdn2/44278286061-1-30216.m4s", audio)

    page = "https://www.bilibili.com/video/BV1test2/"
    video = make_task(
        server.url("/dup/44278286061-1-100022.m4s"),
        MediaKind.MP4,
        title="重复音轨",
        page_url=page,
    )
    siblings = [
        make_task(server.url("/dup/44278286061-1-30216.m4s"), MediaKind.MP4, page_url=page),
        make_task(server.url("/cdn2/44278286061-1-30216.m4s"), MediaKind.MP4, page_url=page),
    ]
    for task in siblings:
        task.size_bytes = len(audio)
        store.upsert_task(task)
    store.upsert_task(video)

    outcome = TaskPipeline(store, settings).run(video)

    assert outcome.output is not None
    info = probe(FFMPEG, outcome.output)
    assert info.has_video and info.has_audio
    # Same track on two CDN hosts: fetch it once, fold both tasks into the owner.
    requested = sum(
        server.state.count(path) for path in ("/dup/44278286061-1-30216.m4s", "/cdn2/44278286061-1-30216.m4s")
    )
    assert requested == 1
    for task in siblings:
        stored = store.get_task(task.id)
        assert stored is not None
        assert stored.status is TaskStatus.SKIPPED
        assert stored.extra["merged_into"] == video.id


def test_audio_only_task_pulls_the_video_sibling(media_assets: Assets, server, settings, store) -> None:
    server.state.add("/rev/44278286061-1-100022.m4s", media_assets.video_only.read_bytes())
    server.state.add("/rev/44278286061-1-30216.m4s", media_assets.audio_only.read_bytes())

    page = "https://www.bilibili.com/video/BV1test3/"
    audio = make_task(
        server.url("/rev/44278286061-1-30216.m4s"),
        MediaKind.MP4,
        title="只有音频",
        page_url=page,
    )
    video = make_task(server.url("/rev/44278286061-1-100022.m4s"), MediaKind.MP4, page_url=page)
    store.upsert_task(audio)
    store.upsert_task(video)

    outcome = TaskPipeline(store, settings).run(audio)

    assert outcome.output is not None
    info = probe(FFMPEG, outcome.output)
    assert info.has_video and info.has_audio
    assert server.state.count("/rev/44278286061-1-100022.m4s") == 1


def test_failed_segment_marks_task_failed(media_assets: Assets, server, settings, store) -> None:
    server.state.add("/broken/0.ts", media_assets.ts_segments[0].read_bytes())
    task = make_task(
        server.url("/broken/index.m3u8"),
        MediaKind.HLS,
        title="缺失分片",
        segments=[
            Segment(idx=0, url=server.url("/broken/0.ts")),
            Segment(idx=1, url=server.url("/broken/missing.ts")),
        ],
    )
    store.upsert_task(task)

    with pytest.raises(PipelineError) as info:
        TaskPipeline(store, settings).run(task)

    assert "分片下载失败" in str(info.value)
    stored = store.get_task(task.id)
    assert stored is not None
    assert stored.status is TaskStatus.FAILED
    assert "missing.ts" in stored.error or "分片" in stored.error
    assert any("失败" in entry["message"] for entry in store.logs(task.id))


def test_unparseable_output_marks_task_failed(server, settings, store) -> None:
    server.state.add("/bad/not-video.mp4", b"<html>this is not a video</html>")
    task = make_task(server.url("/bad/not-video.mp4"), MediaKind.MP4, title="坏文件")
    store.upsert_task(task)

    with pytest.raises(PipelineError) as info:
        TaskPipeline(store, settings).run(task)

    assert "校验失败" in str(info.value)
    stored = store.get_task(task.id)
    assert stored is not None
    assert stored.status is TaskStatus.FAILED
    assert stored.output_path == ""


def test_unexpected_pipeline_error_does_not_leave_downloading_status(
    media_assets: Assets, server, settings, store, monkeypatch: pytest.MonkeyPatch
) -> None:
    server.state.add("/unexpected/clip.mp4", media_assets.clip.read_bytes())
    task = make_task(server.url("/unexpected/clip.mp4"), MediaKind.MP4, title="意外错误")
    store.upsert_task(task)

    def crash(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("unexpected pipeline boom")

    monkeypatch.setattr(TaskPipeline, "_verify", crash)
    with pytest.raises(PipelineError) as info:
        TaskPipeline(store, settings).run(task)

    assert "内部错误" in str(info.value)
    stored = store.get_task(task.id)
    assert stored is not None
    assert stored.status is TaskStatus.FAILED
    assert "unexpected pipeline boom" in stored.error


def test_auto_download_takes_one_candidate_per_page(media_assets: Assets, server, settings, store) -> None:
    payload = media_assets.clip.read_bytes()
    server.state.add("/auto/small.mp4", payload)
    server.state.add("/auto/big.mp4", payload)
    page = "https://site.example/watch/1"
    small = make_task(
        server.url("/auto/small.mp4"),
        MediaKind.MP4,
        title="小文件",
        page_url=page,
        size_bytes=4 * 1024 * 1024,
    )
    big = make_task(
        server.url("/auto/big.mp4"),
        MediaKind.MP4,
        title="大文件",
        page_url=page,
        size_bytes=40 * 1024 * 1024,
    )
    store.upsert_task(small)
    store.upsert_task(big)

    events = []
    auto = AutoDownloader(store, settings, settle=0.0, on_event=events.append)
    auto.offer(small)
    auto.offer(big)
    auto.tick()
    assert auto.finish() == 0

    kinds = [event.kind for event in events]
    started = [event.task.id for event in events if event.kind == "started"]
    assert started == [big.id]
    assert kinds[0] == "started" and kinds[-1] == "finished"
    # Long auto downloads report progress so they never look frozen.
    assert "progress" in kinds
    progress = next(event for event in events if event.kind == "progress")
    assert progress.bytes_done > 0
    assert events[-1].output is not None and events[-1].output.exists()
    # The losing rendition was never requested.
    assert server.state.count("/auto/small.mp4") == 0


def test_auto_progress_keeps_segments_on_byte_ticks(store, settings, monkeypatch) -> None:
    task = make_task(
        "https://cdn.example/v.m3u8",
        MediaKind.HLS,
        segments=[Segment(idx=index, url=f"https://cdn.example/{index}.ts") for index in range(10)],
    )
    store.upsert_task(task)
    clock = {"now": 1000.0}
    monkeypatch.setattr("vcatcher.download.auto.time.monotonic", lambda: clock["now"])

    class FakePipeline:
        def __init__(self, _store, _settings, on_progress=None) -> None:
            self.on_progress = on_progress

        def run(self, fresh):
            # Segment ticks and byte ticks share the callback; the latter must
            # not erase the last known segment position.
            self.on_progress(ProgressEvent(completed=5, total=10, bytes_done=1000))
            clock["now"] = 1011.0
            self.on_progress(ProgressEvent(completed=0, total=0, bytes_done=2000))
            return SimpleNamespace(task=fresh, output=None)

    monkeypatch.setattr("vcatcher.download.auto.TaskPipeline", FakePipeline)
    events = []
    AutoDownloader(store, settings, settle=0.0, on_event=events.append)._run(task)

    progress = [event for event in events if event.kind == "progress"]
    assert len(progress) == 2
    assert (progress[0].completed, progress[0].total) == (5, 10)
    assert (progress[1].completed, progress[1].total) == (5, 10)
    assert progress[1].bytes_done == 2000


def test_auto_download_attempts_drm_but_skips_live(store, settings, monkeypatch) -> None:
    runs: list[str] = []

    class FakePipeline:
        def __init__(self, _store, _settings, on_progress=None) -> None:
            pass

        def run(self, fresh):
            runs.append(fresh.id)
            return SimpleNamespace(task=fresh, output=None)

    monkeypatch.setattr("vcatcher.download.auto.TaskPipeline", FakePipeline)
    events = []
    auto = AutoDownloader(store, settings, settle=0.0, on_event=events.append)
    drm = make_task(
        "https://site.example/movie.m3u8",
        MediaKind.HLS,
        page_url="https://site.example/watch/2",
        segments=[Segment(idx=0, url="https://site.example/0.ts", duration=120.0)],
        extra={"drm": True},
    )
    live = make_task(
        "https://site.example/live.m3u8",
        MediaKind.HLS,
        page_url="https://site.example/watch/3",
        segments=[Segment(idx=0, url="https://site.example/1.ts", duration=30.0)],
        extra={"hls": {"end_list": False}},
    )
    for task in (drm, live):
        store.upsert_task(task)
        auto.offer(task)
    auto.tick()
    assert auto.finish() == 0

    # DRM is metadata, not a veto: a pre-tagged DRM task is still attempted.
    assert runs == [drm.id]
    assert [event.kind for event in events] == ["skipped", "started", "finished"]
    assert events[0].task.id == live.id and "直播" in events[0].message
    assert events[-1].task.id == drm.id


def test_auto_download_recovers_when_starting_thread_fails(store, settings, monkeypatch) -> None:
    runs: list[str] = []

    class FakePipeline:
        def __init__(self, _store, _settings, on_progress=None) -> None:
            pass

        def run(self, fresh):
            runs.append(fresh.id)
            return SimpleNamespace(task=fresh, output=None)

    monkeypatch.setattr("vcatcher.download.auto.TaskPipeline", FakePipeline)
    real_start = threading.Thread.start
    calls = 0

    def flaky_start(self):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("cannot start new thread")
        return real_start(self)

    monkeypatch.setattr(threading.Thread, "start", flaky_start)
    events = []
    auto = AutoDownloader(store, settings, settle=0.0, on_event=events.append)
    task = make_task(
        "https://site.example/thread.mp4",
        MediaKind.MP4,
        page_url="https://site.example/watch/thread",
        size_bytes=4 * 1024 * 1024,
    )
    store.upsert_task(task)
    auto.offer(task)
    auto.tick()

    assert calls == 1
    assert [event.kind for event in events] == ["started", "failed"]
    assert "无法启动自动下载线程" in events[-1].message
    assert task.page_url not in auto._started
    assert not auto.active
    assert runs == []

    # The failed start rolled the per-page gate back, so finish() can retry it.
    assert auto.finish() == 0
    assert calls == 2
    assert runs == [task.id]
    assert [event.kind for event in events] == ["started", "failed", "started", "finished"]
    assert not auto._done_events  # the finished completion holder is pruned


def test_auto_download_announcements_are_bounded(store, settings, monkeypatch) -> None:
    monkeypatch.setattr("vcatcher.download.auto._ANNOUNCED_LIMIT", 2)
    events = []
    auto = AutoDownloader(store, settings, settle=0.0, on_event=events.append)
    for index in range(4):
        live = make_task(
            f"https://site.example/live-{index}.m3u8",
            MediaKind.HLS,
            page_url=f"https://site.example/watch/live-{index}",
            extra={"hls": {"end_list": False}},
        )
        auto.offer(live)

    # Older IDs may be announced again after eviction; that is acceptable for diagnostics.
    assert len(auto._announced) == 2
    assert [event.kind for event in events] == ["skipped"] * 4


def test_cleanup_removes_only_orphan_work_dirs(store, settings) -> None:
    work = settings.home / "work"
    orphan = work / "orphan0001"
    (orphan / "video").mkdir(parents=True)
    (orphan / "video" / "00000.ts").write_bytes(b"\x00" * 512)

    failed_task = make_task("https://site.example/a.m3u8", MediaKind.HLS, title="失败")
    failed_dir = work / failed_task.id / "video"
    failed_dir.mkdir(parents=True)
    (failed_dir / "00000.ts").write_bytes(b"\x00" * 256)
    store.upsert_task(failed_task)
    store.update_status(failed_task.id, TaskStatus.FAILED, error="403")

    active = make_task("https://site.example/b.m3u8", MediaKind.HLS, title="正在下载")
    (work / active.id).mkdir(parents=True)
    store.upsert_task(active)
    store.update_status(active.id, TaskStatus.DOWNLOADING)

    plan = build_plan(settings, store)
    assert [entry.path for entry in plan.remove] == [orphan]
    assert plan.total_bytes == 512

    done = apply_plan(plan)
    assert [entry.path.name for entry in done.remove] == ["orphan0001"]
    assert not orphan.exists()
    # A failed task stays resumable until the user says otherwise.
    assert failed_dir.exists()

    wider = build_plan(settings, store, failed=True)
    assert failed_dir.parent in [entry.path for entry in wider.remove]
    # An in-flight download is never deleted, even with --all.
    sweep = build_plan(settings, store, everything=True)
    assert work / active.id not in [entry.path for entry in sweep.remove]


def test_recover_interrupted_tasks_only_resets_tasks_without_a_live_lock(store, settings) -> None:
    orphan = make_task("https://site.example/orphan.m3u8", MediaKind.HLS, title="被中断")
    live = make_task("https://site.example/live.m3u8", MediaKind.HLS, title="正在下载")
    store.upsert_task(orphan)
    store.upsert_task(live)
    store.update_status(orphan.id, TaskStatus.DOWNLOADING)
    store.update_status(live.id, TaskStatus.MERGING)

    with pipeline_module._task_lock(live.id, settings.home / "locks"):
        assert recover_interrupted_tasks(store, settings) == [orphan.id]
        assert store.get_task(orphan.id).status is TaskStatus.READY  # type: ignore[union-attr]
        assert store.get_task(live.id).status is TaskStatus.MERGING  # type: ignore[union-attr]

    assert recover_interrupted_tasks(store, settings) == [live.id]
    stored = store.get_task(live.id)
    assert stored is not None and stored.status is TaskStatus.READY
    assert "可续传" in stored.error
    assert any("中断" in entry["message"] for entry in store.logs(live.id))


def test_denied_segments_suggest_recapturing(server, settings, store) -> None:
    segments = []
    for index in range(3):
        path = f"/deny/{index}.ts"
        server.state.status_overrides[path] = 403
        segments.append(Segment(idx=index, url=server.url(path)))

    task = make_task(server.url("/deny/index.m3u8"), MediaKind.HLS, title="签名过期", segments=segments)
    store.upsert_task(task)

    with pytest.raises(PipelineError) as info:
        TaskPipeline(store, settings).run(task)

    message = str(info.value)
    assert "HTTP 403" in message
    # A persistent 403 gets exactly one short retry, then the actionable hint.
    assert "vcatcher capture" in message
    assert server.state.count("/deny/0.ts") == 2
    stored = store.get_task(task.id)
    assert stored is not None
    assert stored.status is TaskStatus.FAILED


def test_blob_task_is_rejected_without_network(settings, store) -> None:
    task = make_task(
        "blob:https://site/abc",
        MediaKind.BLOB,
        source="mse",
        status=TaskStatus.SKIPPED,
        error="MSE 流没有可直接下载的地址",
        extra={"downloadable": False},
    )
    store.upsert_task(task)

    with pytest.raises(PipelineError) as info:
        TaskPipeline(store, settings).run(task)

    assert "MSE" in str(info.value)
    assert store.get_task(task.id).status is TaskStatus.SKIPPED  # type: ignore[union-attr]


def test_completed_task_is_skipped_unless_forced(media_assets: Assets, server, settings, store) -> None:
    payload = media_assets.clip.read_bytes()
    server.state.add("/v/again.mp4", payload)
    task = make_task(server.url("/v/again.mp4"), MediaKind.MP4, title="重复下载")
    store.upsert_task(task)

    pipeline = TaskPipeline(store, settings)
    first = pipeline.run(task)
    assert first.already_done is False
    requests_after_first = server.state.count("/v/again.mp4")

    second = pipeline.run(store.get_task(task.id))  # type: ignore[arg-type]
    assert second.already_done is True
    assert server.state.count("/v/again.mp4") == requests_after_first

    forced = pipeline.run(store.get_task(task.id), force=True)  # type: ignore[arg-type]
    assert forced.already_done is False
    assert server.state.count("/v/again.mp4") == requests_after_first + 1


def test_keep_segments_keeps_the_work_dir(media_assets: Assets, server, settings, store) -> None:
    segments = []
    for index, path in enumerate(media_assets.ts_segments):
        server.state.add(f"/keep/{index}.ts", path.read_bytes())
        segments.append(Segment(idx=index, url=server.url(f"/keep/{index}.ts")))

    task = make_task(server.url("/keep/index.m3u8"), MediaKind.HLS, title="保留分片", segments=segments)
    store.upsert_task(task)

    outcome = TaskPipeline(store, settings).run(task, keep_segments=True)

    assert outcome.work_dir is not None and outcome.work_dir.exists()
    assert outcome.output is not None and outcome.output.exists()


def test_output_name_is_sanitised(media_assets: Assets, server, settings, store) -> None:
    server.state.add("/v/odd.mp4", media_assets.clip.read_bytes())
    task = make_task(
        server.url("/v/odd.mp4"),
        MediaKind.MP4,
        title='bad<>:"/\\|?* name',
    )
    store.upsert_task(task)

    outcome = TaskPipeline(store, settings).run(task)
    assert outcome.output is not None
    assert outcome.output.name == "bad name.mp4"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("正常标题", "正常标题"),
        ("a/b\\c", "a b c"),
        ("", "video"),
        ("x" * 200, "x" * 80),
    ],
)
def test_safe_filename(raw: str, expected: str) -> None:
    assert _safe_filename(raw) == expected


# --------------------------------------------------------------------------
# ffmpeg helpers (same real media assets as above)
# --------------------------------------------------------------------------


def test_find_ffmpeg_and_missing_path() -> None:
    assert Path(find_ffmpeg()).exists() or shutil.which(find_ffmpeg())
    with pytest.raises(FFmpegError):
        find_ffmpeg("definitely/not/here/ffmpeg.exe")


def test_concat_list_escaping(tmp_path: Path) -> None:
    odd = tmp_path / "it's a dir" / "seg'1.ts"
    list_path = _write_concat_list([odd], tmp_path / "list.txt")

    text = list_path.read_text(encoding="utf-8")
    assert text.startswith("ffconcat version 1.0")
    assert "\\" not in text.replace(r"'\''", "")  # Windows paths -> forward slashes
    assert "it's a dir" not in text  # apostrophes are escaped

    normal = _write_concat_list([tmp_path / "a.ts"], tmp_path / "list2.txt").read_text(encoding="utf-8")
    assert f"file '{(tmp_path / 'a.ts').resolve().as_posix()}'" in normal


def test_join_fragments_picks_container(media_assets: Assets, tmp_path: Path) -> None:
    assert _needs_byte_concat(media_assets.fmp4_segments) is True
    assert _needs_byte_concat(media_assets.ts_segments) is False

    work = tmp_path / "work"
    frag = join_fragments([media_assets.fmp4_init, *media_assets.fmp4_segments], work, name="video")
    assert frag.suffix == ".mp4"
    info = probe(FFMPEG, frag)
    assert info.duration == pytest.approx(2.0, abs=0.4)
    assert info.has_audio

    ts = join_fragments(media_assets.ts_segments, work / "ts", name="video")
    assert ts.suffix == ".ts"
    assert probe(FFMPEG, ts).duration == pytest.approx(2.0, abs=0.4)


def test_discontinuity_segments_need_the_concat_demuxer() -> None:
    plain = [Segment(idx=0, url="https://cdn/a.ts"), Segment(idx=1, url="https://cdn/b.ts")]
    assert pipeline_module._needs_concat_demuxer(plain) is False

    reset = [Segment(idx=0, url="https://cdn/a.ts", extra={"discontinuity": True})]
    assert pipeline_module._needs_concat_demuxer(reset) is True


def test_remux_ts_to_mp4(media_assets: Assets, tmp_path: Path) -> None:
    joined = concat_demuxer(FFMPEG, media_assets.ts_segments, tmp_path / "joined.ts")
    output = remux(FFMPEG, joined, tmp_path / "final.mp4")

    info = probe(FFMPEG, output)
    assert output.suffix == ".mp4"
    assert info.video_codec == "h264"
    assert (info.width, info.height) == (320, 240)


def test_mux_separate_tracks(media_assets: Assets, tmp_path: Path) -> None:
    output = mux(FFMPEG, media_assets.video_only, media_assets.audio_only, tmp_path / "muxed.mp4")

    info = probe(FFMPEG, output)
    assert info.has_video and info.has_audio
    assert info.duration == pytest.approx(2.0, abs=0.4)


def test_ffmpeg_failure_reports_stderr(tmp_path: Path) -> None:
    with pytest.raises(FFmpegError) as info:
        _run_ffmpeg(FFMPEG, ["-i", str(tmp_path / "missing.mp4"), str(tmp_path / "x.mp4")])

    assert "ffmpeg 失败" in str(info.value)


def test_auto_thresholds_leave_small_media_manual() -> None:
    """Teasers/thumbnails stay manual: below both thresholds they are skipped."""
    small = make_task(
        "https://site.example/teaser.mp4",
        MediaKind.MP4,
        size_bytes=800 * 1024,
        extra={"media_info": {"duration": 12.0}},
    )
    unknown = make_task("https://site.example/unknown.mp4", MediaKind.MP4)
    playlist = make_task(
        "https://site.example/film.m3u8",
        MediaKind.HLS,
        segments=[Segment(idx=idx, url="https://site.example/x.ts", duration=30.0) for idx in range(4)],
    )
    by_size = make_task("https://site.example/big.mp4", MediaKind.MP4, size_bytes=5 * 1024 * 1024)

    assert not _qualifies(small, 60.0, 3.0)
    assert not _qualifies(unknown, 60.0, 3.0)
    assert _qualifies(playlist, 60.0, 3.0)  # 120s of segments
    assert _qualifies(by_size, 60.0, 3.0)  # 5 MiB
