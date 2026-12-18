"""Interleaving tests for the Store's field-level merge semantics.

Each test uses two or more ``Store`` objects (separate SQLite connections) and
stale task snapshots loaded before the other writer commits. No sleeps are
needed: either the operations are sequential but use stale snapshots, or two
threads meet at a barrier after both have read and then write concurrently.
"""

import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING

import pytest

from vcatcher.models import MediaKind, MediaTask, Segment, TaskStatus
from vcatcher.store import Store

if TYPE_CHECKING:
    from pathlib import Path


def make_task(url: str = "https://example.com/watch.m3u8", **overrides: object) -> MediaTask:
    task = MediaTask.create(
        url,
        MediaKind.HLS,
        title="初始标题",
        mime="application/vnd.apple.mpegurl",
        page_url="https://example.com/watch",
        headers={"Referer": "https://example.com/"},
        cookies={"sid": "abc"},
        segments=[
            Segment(idx=0, url="https://example.com/0.ts", duration=4.0),
            Segment(idx=1, url="https://example.com/1.ts", duration=4.0),
        ],
    )
    for name, value in overrides.items():
        setattr(task, name, value)
    return task


def load(store: Store, task_id: str) -> MediaTask:
    task = store.get_task(task_id)
    assert task is not None
    return task


def test_pipeline_completion_keeps_probe_metadata_written_during_download(tmp_path: Path) -> None:
    path = tmp_path / "tasks.db"
    setup = Store(path)
    seed = make_task()
    setup.upsert_task(seed)

    pipeline_store = Store(path)
    probe_store = Store(path)
    # Both hold *old* snapshots from before either write.
    pipeline_task = load(pipeline_store, seed.id)
    probe_task = load(probe_store, seed.id)

    probe_task.extra.update(
        {
            "drm": True,
            "drm_signals": ["com.widevine.alpha"],
            "probe_duration": 42.5,
            "mse": True,
            "mse_codecs": ['video/mp4; codecs="avc1.42E01E"'],
            "mse_blob": "blob:https://example.com/1",
        }
    )
    probe_task.title = "探针识别到的新标题"
    probe_task.segments.append(Segment(idx=2, url="https://example.com/2.ts", duration=4.0))
    probe_task.headers["X-Probe"] = "yes"
    probe_store.upsert_task(probe_task)

    output = tmp_path / "done.mp4"
    pipeline_task.status = TaskStatus.COMPLETED
    pipeline_task.error = ""
    pipeline_task.output_path = str(output)
    pipeline_task.size_bytes = 4096
    pipeline_task.extra["media_info"] = {
        "duration": 12.0,
        "video_codec": "h264",
        "audio_codec": "aac",
    }
    pipeline_store.save_task(pipeline_task)

    reloaded = load(setup, seed.id)
    assert reloaded.status is TaskStatus.COMPLETED
    assert reloaded.output_path == str(output)
    assert reloaded.size_bytes == 4096
    assert reloaded.error == ""
    assert reloaded.extra["media_info"] == pipeline_task.extra["media_info"]
    for key in ("drm", "drm_signals", "probe_duration", "mse", "mse_codecs", "mse_blob"):
        assert reloaded.extra[key] == probe_task.extra[key]
    # The pipeline snapshot never touched title/segments/headers, so the
    # concurrent probe refresh survives too.
    assert reloaded.title == "探针识别到的新标题"
    assert reloaded.segment_count == 3
    assert reloaded.headers["X-Probe"] == "yes"

    # Saving the same old object again must not delete the other writer's keys
    # now that the object's baseline has been advanced to what it wrote.
    pipeline_store.save_task(pipeline_task)
    again = load(setup, seed.id)
    assert again.extra == reloaded.extra
    assert again.title == "探针识别到的新标题"
    assert again.segment_count == 3
    assert again.status is TaskStatus.COMPLETED


def test_stale_detector_upsert_keeps_pipeline_output_and_new_metadata(tmp_path: Path) -> None:
    path = tmp_path / "tasks.db"
    setup = Store(path)
    seed = make_task()
    seed.size_bytes = 100
    setup.upsert_task(seed)

    detector_store = Store(path)
    pipeline_store = Store(path)
    detector = load(detector_store, seed.id)
    pipeline_task = load(pipeline_store, seed.id)

    output = tmp_path / "finished.mp4"
    pipeline_task.status = TaskStatus.COMPLETED
    pipeline_task.error = ""
    pipeline_task.output_path = str(output)
    pipeline_task.size_bytes = 9999
    pipeline_task.extra["media_info"] = {
        "duration": 8.0,
        "video_codec": "h264",
        "audio_codec": "aac",
        "width": 1280,
        "height": 720,
        "size": 9999,
    }
    pipeline_store.save_task(pipeline_task)

    # The detector snapshot is older than the completion; it now refreshes
    # discovery fields and even clears size_bytes like playlist enrichment does.
    detector.title = "刷新后的标题"
    detector.segments.append(Segment(idx=2, url="https://example.com/2.ts", duration=4.0))
    detector.extra["hls"] = {"target_duration": 4.0, "end_list": True, "media_sequence": 0}
    detector.extra["drm"] = True
    detector.size_bytes = None
    detector_store.upsert_task(detector)

    reloaded = load(setup, seed.id)
    assert reloaded.status is TaskStatus.COMPLETED
    assert reloaded.output_path == str(output)
    assert reloaded.size_bytes == 9999
    assert reloaded.error == ""
    assert reloaded.extra["media_info"] == pipeline_task.extra["media_info"]
    assert reloaded.title == "刷新后的标题"
    assert reloaded.segment_count == 3
    assert reloaded.extra["hls"] == {
        "target_duration": 4.0,
        "end_list": True,
        "media_sequence": 0,
    }
    assert reloaded.extra["drm"] is True


@pytest.mark.parametrize("active", [TaskStatus.DOWNLOADING, TaskStatus.MERGING])
def test_stale_active_snapshot_cannot_reopen_ready(tmp_path: Path, active: TaskStatus) -> None:
    path = tmp_path / "tasks.db"
    store = Store(path)
    seed = make_task()
    store.upsert_task(seed)

    # A detector/probe thread read the task while the pipeline had it active.
    store.update_status(seed.id, active)
    stale = load(Store(path), seed.id)
    assert stale.status is active

    # The pipeline is interrupted and recovers the task to ready.
    store.update_status(seed.id, TaskStatus.READY, error="已中断，可续传")

    stale.title = "迟到的发现标题"
    stale.segments.append(Segment(idx=2, url="https://example.com/2.ts", duration=4.0))
    stale.error = ""
    Store(path).upsert_task(stale)

    current = load(store, seed.id)
    assert current.status is TaskStatus.READY
    assert current.error == "已中断，可续传"
    # Discovery work carried by the stale snapshot is still applied.
    assert current.title == "迟到的发现标题"
    assert current.segment_count == 3

    # A snapshot that explicitly flips its status to active is refused as well.
    changed = load(store, seed.id)
    changed.status = active
    changed.title = "再次发现"
    Store(path).upsert_task(changed)
    current = load(store, seed.id)
    assert current.status is TaskStatus.READY
    assert current.title == "再次发现"

    # Even a never-before-seen object cannot move a discovered row into active.
    other = make_task("https://example.com/other.m3u8")
    store.upsert_task(other)
    sneaky = MediaTask.create(other.url, other.kind, status=active)
    store.upsert_task(sneaky)
    assert load(store, other.id).status is TaskStatus.DISCOVERED


def test_discovery_upsert_never_clears_output_path_or_error(tmp_path: Path) -> None:
    path = tmp_path / "tasks.db"
    store = Store(path)
    seed = make_task()
    store.upsert_task(seed)
    store.update_status(
        seed.id,
        TaskStatus.FAILED,
        error="boom",
        output_path=r"C:\downloads\partial.mp4",
    )

    stale = load(Store(path), seed.id)
    stale.title = "失败后的重新发现"
    stale.error = ""
    stale.output_path = ""
    Store(path).upsert_task(stale)

    current = load(store, seed.id)
    assert current.status is TaskStatus.FAILED
    assert current.error == "boom"
    assert current.output_path == r"C:\downloads\partial.mp4"
    assert current.title == "失败后的重新发现"

    # A freshly constructed (no baseline) rediscovery snapshot behaves the same.
    fresh = make_task()
    fresh.title = "再次刷新"
    store.upsert_task(fresh)
    current = load(store, seed.id)
    assert current.status is TaskStatus.FAILED
    assert current.error == "boom"
    assert current.output_path == r"C:\downloads\partial.mp4"
    assert current.title == "再次刷新"


def test_concurrent_discovery_upserts_merge_extra_headers_cookies_segments_size(tmp_path: Path) -> None:
    path = tmp_path / "tasks.db"
    store = Store(path)
    seed = make_task(
        extra={"sources": ["cdp"], "nested": {"base": True}},
        headers={"Referer": "https://example.com/"},
        cookies={"sid": "abc"},
        size_bytes=100,
    )
    store.upsert_task(seed)
    first_store = Store(path)
    stale_store = Store(path)
    first = load(first_store, seed.id)
    stale = load(stale_store, seed.id)

    first.title = "先写入的标题"
    first.segments.append(Segment(idx=2, url="https://example.com/2.ts", duration=4.0))
    first.headers["X-First"] = "1"
    first.cookies["first"] = "1"
    first.extra["drm"] = True
    first.extra["nested"]["first"] = 1
    first.size_bytes = 250
    first_store.upsert_task(first)

    # The second writer read before the first write and changes other fields
    # only (title conflicts, so the later writer's value wins).
    stale.title = "后写入的标题"
    stale.headers["X-Stale"] = "2"
    stale.cookies["stale"] = "2"
    stale.extra["probe_duration"] = 55.0
    stale_store.upsert_task(stale)

    current = load(store, seed.id)
    assert current.title == "后写入的标题"
    # Fields the second snapshot never touched keep the first writer's update.
    assert current.segment_count == 3
    assert current.segments[2].url == "https://example.com/2.ts"
    assert current.size_bytes == 250
    assert current.extra["drm"] is True
    assert current.extra["nested"] == {"base": True, "first": 1}
    # Additions from both writers survive key by key.
    assert current.extra["probe_duration"] == 55.0
    assert current.extra["sources"] == ["cdp"]
    assert current.headers == {"Referer": "https://example.com/", "X-First": "1", "X-Stale": "2"}
    assert current.cookies == {"sid": "abc", "first": "1", "stale": "2"}


def test_stale_discovery_snapshot_does_not_undo_set_title(tmp_path: Path) -> None:
    path = tmp_path / "tasks.db"
    store = Store(path)
    seed = make_task()
    store.upsert_task(seed)
    stale = load(Store(path), seed.id)

    store.set_title(seed.id, "用户手动标题")
    stale.extra["probe_duration"] = 20.0
    Store(path).upsert_task(stale)

    current = load(store, seed.id)
    assert current.title == "用户手动标题"
    assert current.extra["probe_duration"] == 20.0


def _assert_save_merge_result(reloaded: MediaTask, pipeline: MediaTask, tmp_path: Path) -> None:
    assert reloaded.status is TaskStatus.COMPLETED
    assert reloaded.error == ""
    assert reloaded.output_path == str(tmp_path / "merged.mp4")
    assert reloaded.size_bytes == 333
    # Both writers' new keys survive; conflicting keys take this snapshot.
    assert reloaded.extra["media_info"] == pipeline.extra["media_info"]
    assert reloaded.extra["drm"] is True
    assert reloaded.extra["probe_duration"] == 17.25
    assert reloaded.extra["keep"] == "from-pipeline"
    assert reloaded.extra["change"] == "from-pipeline"
    # Explicit deletion of a key the other writer did not touch is applied ...
    assert "drop" not in reloaded.extra
    # ... while a concurrently changed list keeps the other writer's value.
    assert reloaded.extra["sources"] == ["cdp", "proxy"]
    assert reloaded.extra["nested"] == {"a": 10, "b": 2, "c": 3}
    assert reloaded.headers == {"Referer": "https://example.com/changed", "X-Probe": "1"}
    assert reloaded.cookies == {"sid": "new", "probe": "1"}
    # Pipeline did not change these discovery columns.
    assert reloaded.title == "探针标题"
    assert reloaded.segment_count == 3


def test_save_task_merges_fields_and_extra_key_by_key(tmp_path: Path) -> None:
    path = tmp_path / "tasks.db"
    store = Store(path)
    seed = make_task(
        extra={
            "media_info": {"duration": 1.0, "audio_codec": None},
            "keep": "old",
            "change": "old",
            "drop": {"nested": True},
            "nested": {"a": 1, "b": 2},
            "sources": ["cdp"],
        },
        headers={"Referer": "https://example.com/", "X-Old": "gone"},
        cookies={"sid": "abc", "old": "1"},
        size_bytes=100,
    )
    store.upsert_task(seed)

    pipeline_store = Store(path)
    probe_store = Store(path)
    pipeline = load(pipeline_store, seed.id)
    probe = load(probe_store, seed.id)

    # A probe finishes first: it adds keys, changes some that the pipeline also
    # changes, and refreshes discovery metadata.
    probe.extra["drm"] = True
    probe.extra["probe_duration"] = 17.25
    probe.extra["sources"] = ["cdp", "proxy"]
    probe.extra["keep"] = "from-probe"
    probe.extra["change"] = "from-probe"
    probe.headers["X-Probe"] = "1"
    probe.cookies["probe"] = "1"
    probe.title = "探针标题"
    probe.segments.append(Segment(idx=2, url="https://example.com/2.ts", duration=4.0))
    probe.size_bytes = 222
    probe_store.upsert_task(probe)

    # The pipeline snapshot predates the probe write.
    pipeline.extra["media_info"] = {
        "duration": 12.0,
        "video_codec": "h264",
        "audio_codec": "aac",
        "width": 1280,
        "height": 720,
        "size": 333,
    }
    pipeline.extra["keep"] = "from-pipeline"
    pipeline.extra["change"] = "from-pipeline"
    del pipeline.extra["drop"]
    pipeline.extra["nested"]["a"] = 10
    pipeline.extra["nested"]["c"] = 3
    del pipeline.headers["X-Old"]
    pipeline.headers["Referer"] = "https://example.com/changed"
    pipeline.cookies["sid"] = "new"
    del pipeline.cookies["old"]
    pipeline.status = TaskStatus.COMPLETED
    pipeline.error = ""
    pipeline.output_path = str(tmp_path / "merged.mp4")
    pipeline.size_bytes = 333
    pipeline_store.save_task(pipeline)

    reloaded = load(store, seed.id)
    _assert_save_merge_result(reloaded, pipeline, tmp_path)


def test_repeated_save_does_not_lose_merged_remote_keys(tmp_path: Path) -> None:
    path = tmp_path / "tasks.db"
    store = Store(path)
    seed = make_task(extra={"old": "value"})
    store.upsert_task(seed)
    pipeline_store = Store(path)
    probe_store = Store(path)
    pipeline = load(pipeline_store, seed.id)
    probe = load(probe_store, seed.id)

    probe.extra["drm"] = True
    probe.extra["probe_duration"] = 17.25
    probe.title = "探针标题"
    probe_store.upsert_task(probe)

    pipeline.status = TaskStatus.COMPLETED
    pipeline.error = ""
    pipeline.output_path = str(tmp_path / "merged.mp4")
    pipeline.size_bytes = 333
    pipeline.extra["media_info"] = {"duration": 12.0}
    pipeline_store.save_task(pipeline)
    reloaded = load(store, seed.id)

    # The same object can be saved again without losing the merged-in keys:
    # its new baseline is what *it* wrote, not the merged database row.
    pipeline_store.save_task(pipeline)
    again = load(store, seed.id)
    assert again.extra == reloaded.extra
    assert again.extra["drm"] is True
    assert again.extra["probe_duration"] == 17.25
    assert again.extra["media_info"] == {"duration": 12.0}
    assert again.title == "探针标题"


def test_save_task_does_not_recreate_a_missing_row(tmp_path: Path) -> None:
    path = tmp_path / "tasks.db"
    store = Store(path)

    ghost = make_task("https://example.com/ghost.m3u8")
    ghost.status = TaskStatus.COMPLETED
    ghost.output_path = str(tmp_path / "ghost.mp4")
    ghost.size_bytes = 10
    store.save_task(ghost)
    assert store.get_task(ghost.id) is None
    assert store.list_tasks() == []

    seed = make_task("https://example.com/deleted.m3u8")
    store.upsert_task(seed)
    stale = load(Store(path), seed.id)
    assert store.delete_task(seed.id) is True
    stale.title = "删除后迟到的保存"
    stale.status = TaskStatus.COMPLETED
    Store(path).save_task(stale)
    assert store.get_task(seed.id) is None
    assert store.list_tasks() == []

    # upsert_task is still the only inserting API.
    fresh = make_task("https://example.com/inserted.m3u8")
    fresh.status = TaskStatus.READY
    store.upsert_task(fresh)
    inserted = load(store, fresh.id)
    assert inserted.status is TaskStatus.READY
    assert inserted.title == "初始标题"


def test_concurrent_save_and_upsert_with_barrier_keep_both_updates(tmp_path: Path) -> None:
    path = tmp_path / "threads.db"
    setup = Store(path)
    for round_no in range(4):
        seed = make_task(f"https://example.com/thread-{round_no}.m3u8")
        setup.upsert_task(seed)
        barrier = threading.Barrier(2)
        output = tmp_path / f"thread-{round_no}.mp4"

        def finish_download(
            task_id: str = seed.id,
            out: str = str(output),
            n: int = round_no,
            wait_on: threading.Barrier = barrier,
        ) -> None:
            snapshot = load(Store(path), task_id)
            wait_on.wait(timeout=20)
            snapshot.status = TaskStatus.COMPLETED
            snapshot.error = ""
            snapshot.output_path = out
            snapshot.size_bytes = 5000 + n
            snapshot.extra["media_info"] = {"duration": 2.0, "round": n}
            Store(path).save_task(snapshot)

        def record_probe(
            task_id: str = seed.id,
            n: int = round_no,
            wait_on: threading.Barrier = barrier,
        ) -> None:
            snapshot = load(Store(path), task_id)
            wait_on.wait(timeout=20)
            snapshot.extra["drm"] = True
            snapshot.extra["probe_duration"] = 31.5
            snapshot.title = f"探针标题 {n}"
            Store(path).upsert_task(snapshot)

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(finish_download), pool.submit(record_probe)]
            for future in futures:
                future.result(timeout=30)

        loaded = load(setup, seed.id)
        assert loaded.status is TaskStatus.COMPLETED
        assert loaded.error == ""
        assert loaded.output_path == str(output)
        assert loaded.size_bytes == 5000 + round_no
        assert loaded.extra["media_info"] == {"duration": 2.0, "round": round_no}
        assert loaded.extra["drm"] is True
        assert loaded.extra["probe_duration"] == 31.5
        assert loaded.title == f"探针标题 {round_no}"
        assert loaded.segment_count == 2


def test_concurrent_discovery_upserts_keep_each_others_keys(tmp_path: Path) -> None:
    path = tmp_path / "probes.db"
    setup = Store(path)
    for round_no in range(4):
        seed = make_task(f"https://example.com/probe-{round_no}.m3u8")
        setup.upsert_task(seed)
        barrier = threading.Barrier(2)

        def probe(
            key: str,
            value: object,
            task_id: str = seed.id,
            wait_on: threading.Barrier = barrier,
        ) -> None:
            snapshot = load(Store(path), task_id)
            wait_on.wait(timeout=20)
            snapshot.extra[key] = value
            snapshot.extra["sources"] = ["cdp", key]
            Store(path).upsert_task(snapshot)

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [
                pool.submit(probe, "drm", True),
                pool.submit(probe, "probe_duration", 44.0),
            ]
            for future in futures:
                future.result(timeout=30)

        loaded = load(setup, seed.id)
        assert loaded.extra["drm"] is True
        assert loaded.extra["probe_duration"] == 44.0
        # Both wrote the same list key with different values: one must win
        # completely rather than losing either writer's unrelated scalar keys.
        assert loaded.extra["sources"] in (["cdp", "drm"], ["cdp", "probe_duration"])
        assert loaded.status is TaskStatus.DISCOVERED


_LEGACY_SCHEMA = """
CREATE TABLE tasks (
    id          TEXT PRIMARY KEY,
    url         TEXT NOT NULL,
    kind        TEXT NOT NULL,
    status      TEXT NOT NULL,
    mime        TEXT NOT NULL DEFAULT '',
    page_url    TEXT NOT NULL DEFAULT '',
    title       TEXT NOT NULL DEFAULT '',
    size_bytes  INTEGER,
    source      TEXT NOT NULL DEFAULT 'cdp',
    headers     TEXT NOT NULL DEFAULT '{}',
    cookies     TEXT NOT NULL DEFAULT '{}',
    segments    TEXT NOT NULL DEFAULT '[]',
    output_path TEXT NOT NULL DEFAULT '',
    error       TEXT NOT NULL DEFAULT '',
    extra       TEXT NOT NULL DEFAULT '{}',
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);
CREATE TABLE task_logs (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL,
    ts      TEXT NOT NULL,
    level   TEXT NOT NULL,
    message TEXT NOT NULL,
    FOREIGN KEY (task_id) REFERENCES tasks(id) ON DELETE CASCADE
);
"""


def test_database_created_by_old_schema_still_works(tmp_path: Path) -> None:
    path = tmp_path / "legacy.db"
    connection = sqlite3.connect(path)
    connection.executescript(_LEGACY_SCHEMA)
    connection.execute(
        "INSERT INTO tasks (id, url, kind, status, title, extra, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "legacy0001",
            "https://example.com/legacy.mp4",
            "mp4",
            "ready",
            "旧库任务",
            '{"probe_duration": 12.5}',
            "2026-01-01T00:00:00+00:00",
            "2026-01-01T00:00:00+00:00",
        ),
    )
    connection.commit()
    connection.close()

    store = Store(path)
    task = load(store, "legacy0001")
    assert task.title == "旧库任务"
    assert task.extra["probe_duration"] == 12.5

    task.extra["media_info"] = {"duration": 5.0}
    task.status = TaskStatus.COMPLETED
    task.output_path = str(tmp_path / "legacy-out.mp4")
    task.size_bytes = 321
    store.save_task(task)

    reloaded = load(store, "legacy0001")
    assert reloaded.status is TaskStatus.COMPLETED
    assert reloaded.extra["probe_duration"] == 12.5
    assert reloaded.extra["media_info"] == {"duration": 5.0}
    assert reloaded.output_path == str(tmp_path / "legacy-out.mp4")
    assert reloaded.size_bytes == 321
