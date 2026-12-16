import json
import tomllib
from typing import TYPE_CHECKING

import pytest
from typer.testing import CliRunner

from vcatcher import __version__
from vcatcher.cli import app

if TYPE_CHECKING:
    from pathlib import Path

runner = CliRunner()


def test_help_and_version(home: Path) -> None:  # noqa: ARG001 - requests the isolated env
    result = runner.invoke(app, ["--help"])
    assert result.exit_code == 0
    for command in ("capture", "download", "list", "show", "clean", "config", "doctor", "version"):
        assert command in result.output


def test_no_args_launches_the_panel(home: Path, monkeypatch) -> None:  # noqa: ARG001 - isolated env
    calls: list[tuple[int | None, bool | None]] = []

    def fake_serve(_settings, _store, *, port=None, open_browser=None) -> None:
        calls.append((port, open_browser))

    monkeypatch.setattr("vcatcher.panel.app.serve", fake_serve)

    result = runner.invoke(app, [])

    assert result.exit_code == 0, result.output
    assert calls == [(8765, True)]
    assert "http://127.0.0.1:8765/" in result.output


def test_download_stops_cleanly_on_interrupt(home: Path, store, monkeypatch) -> None:  # noqa: ARG001
    from vcatcher.models import MediaKind, MediaTask, TaskStatus

    task = MediaTask.create("https://cdn.example.com/v/interrupt.mp4", MediaKind.MP4)
    task.status = TaskStatus.READY
    store.upsert_task(task)

    def boom(_self: object, *_args: object, **_kwargs: object) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr("vcatcher.download.pipeline.TaskPipeline.run", boom)

    result = runner.invoke(app, ["download", task.id])

    assert result.exit_code == 130
    assert "已中断" in result.output
    assert store.get_task(task.id).status is TaskStatus.READY


def test_entry_point_turns_ctrl_c_into_exit_130(monkeypatch) -> None:
    from vcatcher import cli as cli_module

    def boom(*_args: object, **_kwargs: object) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(cli_module, "app", boom)

    with pytest.raises(SystemExit) as excinfo:
        cli_module.run()

    assert excinfo.value.code == 130

    version = runner.invoke(app, ["version"])
    assert version.exit_code == 0
    assert __version__ in version.output


def test_clean_dry_run_keeps_orphans(home: Path) -> None:
    orphan = home / "work" / "orphan0001" / "video"
    orphan.mkdir(parents=True)
    (orphan / "00000.ts").write_bytes(b"\x00" * 128)

    preview = runner.invoke(app, ["clean", "--dry-run"])
    assert preview.exit_code == 0, preview.output
    assert "orphan0001" in preview.output
    assert (home / "work" / "orphan0001").exists()

    removed = runner.invoke(app, ["clean"])
    assert removed.exit_code == 0, removed.output
    assert "已删除 1 个目录" in removed.output
    assert not (home / "work" / "orphan0001").exists()


def test_version(home: Path) -> None:  # noqa: ARG001 - requests the isolated env
    result = runner.invoke(app, ["version"])
    assert result.exit_code == 0
    assert __version__ in result.output


def test_config_show_and_path(home: Path) -> None:  # noqa: ARG001 - requests the isolated env
    shown = runner.invoke(app, ["config"])
    assert shown.exit_code == 0
    # Keys are listed per section with their short name plus a description.
    assert "concurrency" in shown.output
    assert "下载" in shown.output
    assert "8765" in shown.output
    assert "同时下载几个任务" in shown.output

    locations = runner.invoke(app, ["config", "path"])
    assert locations.exit_code == 0
    assert "配置文件" in locations.output
    assert "tasks.db" in locations.output
    assert "profile" in locations.output


def test_config_set_persists(home: Path) -> None:
    result = runner.invoke(app, ["config", "set", "download.concurrency", "8"])
    assert result.exit_code == 0, result.output

    with (home / "config.toml").open("rb") as fh:
        saved = tomllib.load(fh)
    assert saved["download"]["concurrency"] == 8

    bad = runner.invoke(app, ["config", "set", "download.concurrency", "many"])
    assert bad.exit_code == 1


def test_list_empty_message(home: Path) -> None:  # noqa: ARG001 - requests the isolated env
    result = runner.invoke(app, ["list"])
    assert result.exit_code == 0
    assert "还没有识别到" in result.output


def test_list_rejects_unknown_status(home: Path) -> None:  # noqa: ARG001 - requests the isolated env
    result = runner.invoke(app, ["list", "--status", "nope"])
    assert result.exit_code == 1
    assert "未知状态" in result.output


def test_list_and_show_json(home: Path) -> None:
    from vcatcher.models import MediaKind, MediaTask
    from vcatcher.store import Store

    store = Store(home / "tasks.db")
    task = MediaTask.create("https://example.com/v.m3u8", MediaKind.HLS, title="标题")
    store.upsert_task(task)

    listed = runner.invoke(app, ["list", "--json"])
    assert listed.exit_code == 0
    payload = json.loads(listed.output)
    assert payload[0]["id"] == task.id
    assert payload[0]["kind"] == "hls"

    shown = runner.invoke(app, ["show", task.id[:6], "--json"])
    assert shown.exit_code == 0
    assert json.loads(shown.output)["task"]["title"] == "标题"


def test_show_missing_task(home: Path) -> None:  # noqa: ARG001 - requests the isolated env
    result = runner.invoke(app, ["show", "deadbeef"])
    assert result.exit_code == 1
    assert "错误" in result.output


def test_capture_rejects_non_http_url(home: Path) -> None:  # noqa: ARG001 - requests the isolated env
    result = runner.invoke(app, ["capture", "file:///etc/passwd"])
    assert result.exit_code == 1
    assert "http" in result.output


def test_doctor_runs(home: Path) -> None:
    result = runner.invoke(app, ["doctor"])
    # Playwright browsers may be absent on a fresh machine -> exit 1 with WARN.
    assert result.exit_code in (0, 1)
    assert "自检" in result.output
    assert (home / "logs").is_dir()


def test_doctor_flags_a_missing_configured_ffmpeg(
    home: Path,  # noqa: ARG001 - requests the isolated env
    settings,
    store,
) -> None:
    from vcatcher.doctor import run_checks

    settings.ffmpeg.path = "definitely/not/here/ffmpeg.exe"
    checks = {check.name: check for check in run_checks(settings, store)}
    assert checks["ffmpeg"].status == "fail"
    assert "不存在" in checks["ffmpeg"].detail


def test_delete_removes_records_only(home: Path, store) -> None:  # noqa: ARG001 - isolated env
    from vcatcher.models import MediaKind, MediaTask

    task = MediaTask.create("https://cdn.example.com/v/a.mp4", MediaKind.MP4, title="待删")
    store.upsert_task(task)

    result = runner.invoke(app, ["delete", task.id])
    assert result.exit_code == 0, result.output
    assert "已删除" in result.output
    assert store.get_task(task.id) is None


def test_delete_skips_tasks_that_are_downloading(
    home: Path,  # noqa: ARG001 - requests the isolated env
    store,
) -> None:
    from vcatcher.models import MediaKind, MediaTask, TaskStatus

    task = MediaTask.create("https://cdn.example.com/v/b.mp4", MediaKind.MP4)
    task.status = TaskStatus.DOWNLOADING
    store.upsert_task(task)

    result = runner.invoke(app, ["delete", task.id])
    assert result.exit_code == 1
    assert "正在下载中" in result.output
    assert store.get_task(task.id) is not None

    forced = runner.invoke(app, ["delete", task.id, "--force"])
    assert forced.exit_code == 0
    assert store.get_task(task.id) is None


def test_download_all_processes_waiting_tasks(
    home: Path,  # noqa: ARG001 - requests the isolated env
    store,
    monkeypatch,
) -> None:
    from vcatcher import cli as cli_module
    from vcatcher.models import MediaKind, MediaTask, TaskStatus

    ready = MediaTask.create("https://cdn.example.com/v/ready.mp4", MediaKind.MP4)
    done = MediaTask.create("https://cdn.example.com/v/done.mp4", MediaKind.MP4)
    done.status = TaskStatus.COMPLETED
    store.upsert_task(ready)
    store.upsert_task(done)

    seen: list[str] = []

    def fake_one(store_arg, _settings, task, _options) -> None:
        seen.append(task.id)
        task.status = TaskStatus.COMPLETED
        store_arg.update_status(task.id, TaskStatus.COMPLETED)

    monkeypatch.setattr(cli_module, "_download_one", fake_one)
    result = runner.invoke(app, ["download", "--all"])

    assert result.exit_code == 0, result.output
    assert seen == [ready.id]
    assert "全部完成（1 个任务）" in result.output


def test_open_reports_a_missing_output(home: Path, store) -> None:  # noqa: ARG001 - isolated env
    from vcatcher.models import MediaKind, MediaTask

    task = MediaTask.create("https://cdn.example.com/v/none.mp4", MediaKind.MP4)
    store.upsert_task(task)

    result = runner.invoke(app, ["open", task.id])
    assert result.exit_code == 1
    assert "还没有输出文件" in result.output
