"""Core data layer: configuration, models and the SQLite task store."""

from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from vcatcher.config import (
    ConfigError,
    Settings,
    load_settings,
    save_settings,
    set_value,
)
from vcatcher.models import (
    MediaKind,
    MediaTask,
    Segment,
    TaskStatus,
    human_duration,
    human_size,
    local_time,
)

if TYPE_CHECKING:
    from vcatcher.store import Store

# --------------------------------------------------------------------------
# configuration
# --------------------------------------------------------------------------


def test_save_and_reload_roundtrip(home: Path) -> None:
    settings = load_settings()
    settings.download.concurrency = 9
    settings.general.output_dir = "./saved"
    settings.capture.channel = "msedge"

    path = save_settings(settings)
    assert path == home / "config.toml"

    reloaded = load_settings()
    assert reloaded.download.concurrency == 9
    assert reloaded.general.output_dir == "./saved"
    assert reloaded.capture.channel == "msedge"


def test_set_value_coerces_by_field_type(settings: Settings) -> None:
    assert set_value(settings, "download.concurrency", "12") == 12
    assert set_value(settings, "capture.headless", "yes") is True
    assert set_value(settings, "capture.listen_seconds", "90") == 90.0
    assert set_value(settings, "general.output_dir", "./x") == "./x"
    assert settings.download.concurrency == 12
    assert settings.capture.headless is True


@pytest.mark.parametrize(
    ("key", "value"),
    [("download.concurrency", "abc"), ("capture.headless", "maybe"), ("nope.key", "1")],
)
def test_set_value_rejects_bad_input(settings: Settings, key: str, value: str) -> None:
    with pytest.raises((KeyError, ValueError)):
        set_value(settings, key, value)


def test_set_value_rejects_group_path_without_corrupting_settings(settings: Settings) -> None:
    proxy = settings.capture.proxy
    with pytest.raises(ValueError, match="分组"):
        set_value(settings, "capture.proxy", "nope")
    assert settings.capture.proxy is proxy


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("panel.port", "70000"),
        ("panel.port", "0"),
        ("download.concurrency", "0"),
        ("download.segment_workers", "0"),
        ("download.retries", "-1"),
        ("capture.listen_seconds", "0"),
        ("capture.channel", "evil-browser"),
        ("capture.proxy.upstream", "http://127.0.0.1:notaport"),
    ],
)
def test_set_value_rejects_out_of_range_values(settings: Settings, key: str, value: str) -> None:
    before = repr(settings)
    with pytest.raises(ValueError, match="配置项 "):
        set_value(settings, key, value)
    assert repr(settings) == before


def test_failed_save_preserves_the_previous_config_file(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    settings = load_settings()
    settings.download.concurrency = 7
    save_settings(settings)
    before = (home / "config.toml").read_bytes()
    settings.download.concurrency = 8

    def broken_dump(_data: object, handle: object) -> None:
        handle.write(b"[download]\nconcurrency = ")  # type: ignore[attr-defined]
        raise OSError("disk full")

    monkeypatch.setattr("vcatcher.config.tomli_w.dump", broken_dump)
    with pytest.raises(OSError, match="disk full"):
        save_settings(settings)

    assert (home / "config.toml").read_bytes() == before
    assert load_settings().download.concurrency == 7
    assert not list(home.glob(".config.toml.*.tmp"))


def test_every_setting_has_help_text(settings: Settings) -> None:
    from vcatcher.config import CONFIG_SECTIONS, SETTING_HELP, setting_leaves

    assert set(SETTING_HELP) == {
        path
        for section in CONFIG_SECTIONS
        for path, _ in setting_leaves(getattr(settings, section), prefix=f"{section}.")
    }


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("[general]\nfuture_option = 1\n", "未知配置项：general.future_option"),
        ('[download]\nconcurrency = "many"\n', "download.concurrency"),
        ("[general\noutput_dir = 'x'\n", "解析失败"),
    ],
)
def test_bad_config_is_reported_as_config_error(home: Path, text: str, message: str) -> None:
    (home / "config.toml").write_text(text, encoding="utf-8")
    with pytest.raises(ConfigError, match=message):
        load_settings()


def test_missing_config_falls_back_to_defaults(home: Path) -> None:
    assert not (home / "config.toml").exists()
    loaded = load_settings()
    # With VCATCHER_HOME set, every default stays inside that home.
    assert loaded.general.output_dir == str(home / "downloads")
    assert (loaded.work_dir, loaded.db_path, loaded.log_dir, loaded.profile_dir) == (
        home / "work",
        home / "tasks.db",
        home / "logs",
        home / "profile",
    )
    assert loaded.capture.headless is False


def test_dev_checkout_defaults_live_in_the_project(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("VCATCHER_HOME", raising=False)
    from vcatcher.config import _default_home, _default_output_dir, _project_root

    root = _project_root()
    assert root is not None and _default_home() == root / ".vcatcher"
    assert Path(_default_output_dir()) == root / "downloads"


def test_each_data_path_can_point_somewhere_else(
    home: Path,  # noqa: ARG001 - requesting `home` applies the isolated env
    tmp_path: Path,
) -> None:
    loaded = load_settings()
    loaded.general.work_dir = str(tmp_path / "segments")
    loaded.general.output_dir = str(tmp_path / "media")

    assert loaded.work_dir == tmp_path / "segments"
    assert loaded.output_dir == tmp_path / "media"

    loaded.ensure_dirs()
    for path in (loaded.work_dir, loaded.log_dir, loaded.profile_dir):
        assert path.is_dir()
    assert loaded.db_path.parent.is_dir()


# --------------------------------------------------------------------------
# models
# --------------------------------------------------------------------------


def test_derived_properties() -> None:
    hls = MediaTask.create(
        "https://x/a.m3u8",
        MediaKind.HLS,
        segments=[
            Segment(idx=0, url="https://x/0.ts", duration=4.0),
            Segment(idx=1, url="https://x/1.ts"),
            Segment(idx=2, url="https://x/2.ts", duration=2.5),
        ],
    )
    assert hls.extension == ".mp4"
    assert hls.is_playlist is True
    assert hls.duration_seconds == 6.5

    mp4 = MediaTask.create("https://x/a.mp4", MediaKind.MP4)
    assert mp4.extension == ".mp4"
    assert mp4.is_playlist is False
    assert mp4.duration_seconds is None
    assert MediaTask.create("https://x/a.mpd", MediaKind.DASH).is_playlist is True


@pytest.mark.parametrize(
    ("value", "expected"),
    [(None, "-"), (512, "512 B"), (1536, "1.5 KiB"), (5 * 1024**2, "5.0 MiB")],
)
def test_human_size(value: int | None, expected: str) -> None:
    assert human_size(value) == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [(None, "-"), (45, "0:45"), (3725, "1:02:05")],
)
def test_human_duration(value: float | None, expected: str) -> None:
    assert human_duration(value) == expected


def test_local_time_converts_utc_and_keeps_bad_input() -> None:
    rendered = local_time("2026-01-02T03:04:05+00:00")
    assert rendered.startswith("2026-01-0")
    assert "+00:00" not in rendered
    assert local_time("not-a-time") == "not-a-time"


# --------------------------------------------------------------------------
# store
# --------------------------------------------------------------------------


def make_task(url: str = "https://example.com/a.m3u8") -> MediaTask:
    return MediaTask.create(
        url,
        MediaKind.HLS,
        mime="application/vnd.apple.mpegurl",
        page_url="https://example.com/watch",
        title="示例视频",
        headers={"Referer": "https://example.com/", "User-Agent": "UA"},
        cookies={"sid": "abc"},
        segments=[
            Segment(idx=0, url="https://example.com/0.ts", duration=4.0),
            Segment(idx=1, url="https://example.com/1.ts", duration=4.0, byte_range=(0, 1023)),
        ],
    )


def test_upsert_and_get_roundtrip(store: Store) -> None:
    task = make_task()
    store.upsert_task(task)

    loaded = store.get_task(task.id)
    assert loaded is not None
    assert loaded.url == task.url
    assert loaded.kind is MediaKind.HLS
    assert loaded.status is TaskStatus.DISCOVERED
    assert loaded.headers["Referer"] == "https://example.com/"
    assert loaded.cookies == {"sid": "abc"}
    assert loaded.segment_count == 2
    assert loaded.segments[1].byte_range == (0, 1023)
    assert loaded.duration_seconds == 8.0


def test_task_id_is_deterministic() -> None:
    first = MediaTask.create("https://x/y.mp4", MediaKind.MP4)
    again = MediaTask.create("https://x/y.mp4", MediaKind.MP4)
    other = MediaTask.create("https://x/z.mp4", MediaKind.MP4)

    assert first.id == again.id
    assert first.id != other.id


def test_rediscovery_keeps_finished_state(store: Store) -> None:
    task = make_task()
    store.upsert_task(task)
    store.update_status(task.id, TaskStatus.COMPLETED, output_path=r"C:\downloads\a.mp4", error="")

    refreshed = make_task()
    refreshed.segments.append(Segment(idx=2, url="https://example.com/2.ts", duration=4.0))
    store.upsert_task(refreshed)

    loaded = store.get_task(task.id)
    assert loaded is not None
    assert loaded.status is TaskStatus.COMPLETED
    assert loaded.output_path.endswith("a.mp4")
    assert loaded.segment_count == 3  # discovery data is still refreshed

    # A failed task keeps its error until a real download clears it.
    store.update_status(task.id, TaskStatus.FAILED, error="boom")
    store.upsert_task(make_task())
    failed = store.get_task(task.id)
    assert failed is not None and failed.status is TaskStatus.FAILED and failed.error == "boom"

    store.update_status(task.id, TaskStatus.DOWNLOADING, error="")
    cleared = store.get_task(task.id)
    assert cleared is not None and cleared.error == ""


def test_resolve_by_prefix_and_ambiguity(store: Store) -> None:
    first = make_task("https://example.com/one.m3u8")
    second = make_task("https://example.com/two.m3u8")
    store.upsert_task(first)
    store.upsert_task(second)

    assert store.resolve_task(first.id).id == first.id
    assert store.resolve_task(first.id[:6]).id == first.id

    with pytest.raises(KeyError):
        store.resolve_task("ffffffffff")
    with pytest.raises(ValueError, match="ambiguous task id"):
        store.resolve_task("")


def test_list_filters_and_counts(store: Store) -> None:
    a = make_task("https://example.com/a.m3u8")
    b = MediaTask.create("https://example.com/b.mp4", MediaKind.MP4)
    store.upsert_task(a)
    store.upsert_task(b)
    store.update_status(b.id, TaskStatus.READY)

    assert {t.id for t in store.list_tasks()} == {a.id, b.id}
    assert [t.id for t in store.list_tasks(status=TaskStatus.READY)] == [b.id]
    assert [t.id for t in store.list_tasks(kind="hls")] == [a.id]
    assert store.counts() == {"discovered": 1, "ready": 1}


def test_logs_are_kept_per_task_and_deleted_with_task(store: Store) -> None:
    task = make_task()
    store.upsert_task(task)
    store.add_log(task.id, "开始识别", "info")
    store.add_log(task.id, "分片 3 失败", "warning")

    entries = store.logs(task.id)
    assert [entry["message"] for entry in entries] == ["开始识别", "分片 3 失败"]
    assert entries[1]["level"] == "WARNING"

    assert store.delete_task(task.id) is True
    assert store.get_task(task.id) is None
    assert store.logs(task.id) == []


def test_logs_return_the_most_recent_entries(store: Store) -> None:
    task = make_task()
    store.upsert_task(task)
    for index in range(6):
        store.add_log(task.id, f"line {index}")

    recent = store.logs(task.id, limit=3)
    assert [entry["message"] for entry in recent] == ["line 3", "line 4", "line 5"]


def test_installed_copy_output_dir_lives_in_home(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("VCATCHER_HOME", raising=False)
    from vcatcher.config import _default_home, _default_output_dir

    monkeypatch.setattr("vcatcher.config._project_root", lambda: None)
    assert Path(_default_output_dir()) == _default_home() / "downloads"


def test_effective_duration_prefers_playlist_then_probe() -> None:
    playlist = MediaTask.create(
        "https://x/a.m3u8",
        MediaKind.HLS,
        segments=[Segment(idx=0, url="https://x/0.ts", duration=30.0)],
        extra={"probe_duration": 999.0},
    )
    assert playlist.effective_duration == 30.0

    probed = MediaTask.create("https://x/a.mp4", MediaKind.MP4, extra={"probe_duration": 125.4})
    assert probed.effective_duration == 125.4

    unknown = MediaTask.create("https://x/b.mp4", MediaKind.MP4)
    assert unknown.effective_duration is None
