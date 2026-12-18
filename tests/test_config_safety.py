"""Config transactions, cross-process merge, redaction and runtime upstream."""

import logging
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from vcatcher.capture.proxy import ProxySettings, resolve_download_proxy, resolve_upstream
from vcatcher.cli import app as cli_app
from vcatcher.config import (
    Settings,
    clear_runtime_upstream,
    load_settings,
    redact_url_credentials,
    runtime_upstream,
    save_settings,
    set_runtime_upstream,
    update_setting,
)
from vcatcher.panel import create_app

TOKEN = "test-token"  # noqa: S105 - throwaway test value
AUTH = {"X-Vcatcher-Token": TOKEN}
UPSTREAM = "http://alice:s3cret@127.0.0.1:7897"
DOWNLOAD_PROXY = "socks5://bob:hunter2@127.0.0.1:1080"


def test_failed_panel_save_keeps_memory_disk_and_returns_clear_error(
    home, settings, store, monkeypatch
) -> None:
    settings.download.concurrency = 5
    save_settings(settings)
    before = (home / "config.toml").read_bytes()
    client = TestClient(create_app(settings, store, token=TOKEN))

    def broken_dump(_data: object, _handle: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr("vcatcher.config.tomli_w.dump", broken_dump)
    with pytest.raises(OSError, match="disk full"):
        update_setting(settings, "download.concurrency", "9")
    response = client.post(
        "/api/config",
        headers=AUTH,
        json={"path": "download.concurrency", "value": "9"},
    )

    assert response.status_code == 500
    assert "保存配置失败" in response.json()["detail"]
    assert settings.download.concurrency == 5
    assert load_settings().download.concurrency == 5
    assert (home / "config.toml").read_bytes() == before


def test_stale_settings_objects_do_not_overwrite_each_others_keys(home) -> None:
    path = home / "config.toml"
    first = load_settings(path)
    second = load_settings(path)

    update_setting(first, "download.concurrency", "7")
    update_setting(second, "download.retries", "5")
    disk = load_settings(path)
    assert disk.download.concurrency == 7
    assert disk.download.retries == 5
    assert first.download.concurrency == 7
    assert second.download.retries == 5
    assert disk.capture.proxy.upstream == "http://127.0.0.1:7897"


def test_concurrent_config_updates_keep_both_keys(home) -> None:
    path = home / "config.toml"
    save_settings(Settings(home=home, config_path=path))
    barrier = threading.Barrier(2)

    def worker(key: str, value: str) -> None:
        stale = load_settings(path)
        barrier.wait()
        update_setting(stale, key, value)

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [
            pool.submit(worker, "download.concurrency", "7"),
            pool.submit(worker, "download.retries", "5"),
        ]
        for future in futures:
            future.result(timeout=10)

    disk = load_settings(path)
    assert disk.download.concurrency == 7 and disk.download.retries == 5


def test_credential_redaction_and_masked_write_roundtrip(home, settings, store) -> None:
    path = home / "config.toml"
    settings.capture.proxy.enabled = True
    settings.capture.proxy.upstream = UPSTREAM
    settings.download.proxy = DOWNLOAD_PROXY
    save_settings(settings)
    client = TestClient(create_app(settings, store, token=TOKEN))

    payload = client.get("/api/config")
    assert payload.status_code == 200
    assert "s3cret" not in payload.text and "hunter2" not in payload.text
    values = payload.json()["values"]
    assert values["capture.proxy.upstream"]["has_credentials"] is True
    assert values["download.proxy"]["has_credentials"] is True
    masked = values["capture.proxy.upstream"]["value"]
    assert masked == "http://***@127.0.0.1:7897"
    assert redact_url_credentials(UPSTREAM) == masked

    # Re-posting the mask is a no-op, not saving "***" as a credential.
    same = client.post("/api/config", headers=AUTH, json={"path": "capture.proxy.upstream", "value": masked})
    assert same.status_code == 200 and same.json()["value"] == masked
    assert load_settings(path).capture.proxy.upstream == UPSTREAM
    # Editing a different key keeps both raw credentials.
    changed = client.post("/api/config", headers=AUTH, json={"path": "download.retries", "value": "5"})
    assert changed.status_code == 200
    disk = load_settings(path)
    assert disk.capture.proxy.upstream == UPSTREAM and disk.download.proxy == DOWNLOAD_PROXY
    assert disk.download.retries == 5
    # A mask pointing somewhere else is rejected rather than used as a password.
    bad = client.post(
        "/api/config",
        headers=AUTH,
        json={"path": "capture.proxy.upstream", "value": "http://***@evil.example:8080"},
    )
    assert bad.status_code == 400 and "掩码" in bad.json()["detail"]
    assert load_settings(path).capture.proxy.upstream == UPSTREAM
    reloaded = client.post("/api/config/reload", headers=AUTH)
    assert reloaded.status_code == 200
    assert "s3cret" not in reloaded.text and "hunter2" not in reloaded.text
    assert settings.capture.proxy.upstream == UPSTREAM

    doctor = client.get("/api/doctor")
    assert doctor.status_code == 200
    assert "s3cret" not in doctor.text and "alice:" not in doctor.text

    result = CliRunner().invoke(cli_app, ["config"])
    assert result.exit_code == 0, result.output
    assert "s3cret" not in result.output and "hunter2" not in result.output


def test_proxy_warning_and_log_arguments_hide_credentials(caplog, monkeypatch) -> None:
    config = ProxySettings(upstream=UPSTREAM)
    monkeypatch.setattr("vcatcher.capture.proxy.upstream_reachable", lambda *_a, **_kw: False)
    monkeypatch.setattr("vcatcher.capture.proxy.detect_upstreams", lambda *_a, **_kw: [])
    with caplog.at_level(logging.WARNING, logger="vcatcher.proxy"):
        assert resolve_upstream(config) == ""

    assert "s3cret" not in caplog.text and "alice:" not in caplog.text
    mode = "upstream:" + UPSTREAM
    assert "s3cret" not in redact_url_credentials(mode)
    assert redact_url_credentials(mode) == "upstream:http://***@127.0.0.1:7897"


def test_runtime_upstream_is_per_owner_and_never_mutates_config(home, settings) -> None:
    settings.capture.proxy.enabled = True
    original = "http://user:pass@127.0.0.1:7897"
    settings.capture.proxy.upstream = original
    save_settings(settings)
    first, second = object(), object()
    set_runtime_upstream(settings, "http://127.0.0.1:9999", first)
    assert runtime_upstream(settings) == "http://127.0.0.1:9999"
    assert settings.capture.proxy.upstream == original
    assert settings.download_proxy == "http://127.0.0.1:9999"
    assert resolve_download_proxy(settings) == "http://127.0.0.1:9999"

    set_runtime_upstream(settings, "http://127.0.0.1:10000", second)
    clear_runtime_upstream(settings, first)
    assert runtime_upstream(settings) == "http://127.0.0.1:10000"
    clear_runtime_upstream(settings, second)
    assert runtime_upstream(settings) is None
    assert settings.capture.proxy.upstream == original
    path = home / "config.toml"
    update_setting(settings, "download.retries", "5")
    assert load_settings(path).capture.proxy.upstream == original
