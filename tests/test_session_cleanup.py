"""Capture startup unwinds proxy resources and keeps configured secrets."""

from typing import Any

import pytest

from vcatcher.capture.proxy import resolve_download_proxy
from vcatcher.capture.session import CaptureOptions, CaptureSession
from vcatcher.config import runtime_upstream


def _session(settings, store, **kwargs: Any) -> CaptureSession:
    return CaptureSession(
        settings,
        store,
        CaptureOptions(url="https://site.example/watch", auto_download=False, **kwargs),
    )


def test_detector_construction_failure_stops_proxy_and_clears_runtime_upstream(
    settings, store, monkeypatch
) -> None:
    original = "http://alice:s3cret@127.0.0.1:7897"
    settings.capture.proxy.enabled = True
    settings.capture.proxy.upstream = original
    stopped: list[str] = []

    class FakeProxy:
        upstream = "http://127.0.0.1:9999"
        proxy_url = "http://127.0.0.1:8081"

        def stop(self) -> None:
            stopped.append(self.upstream)

    class FakeTail:
        pass

    seen_during_detector: list[tuple[str, str | None]] = []

    def broken_detector(*_args: Any, **_kwargs: Any):
        seen_during_detector.append((settings.capture.proxy.upstream, resolve_download_proxy(settings)))
        raise RuntimeError("database read failed")

    monkeypatch.setattr(CaptureSession, "_start_proxy", lambda _self: (FakeProxy(), FakeTail()))
    monkeypatch.setattr("vcatcher.capture.detector.MediaDetector", broken_detector)
    monkeypatch.setattr(
        "vcatcher.capture.browser.open_browser",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("browser must not open")),
    )
    session = _session(settings, store)
    with pytest.raises(RuntimeError, match="database read failed"):
        session._loop()

    assert stopped == ["http://127.0.0.1:9999"]
    assert seen_during_detector == [(original, "http://127.0.0.1:9999")]
    assert settings.capture.proxy.upstream == original
    assert runtime_upstream(settings) is None
    assert session._ctx is None


def test_unexpected_proxy_start_failure_stops_partially_started_proxy(settings, store, monkeypatch) -> None:
    stopped: list[str] = []

    class FakeMitm:
        def __init__(self, _settings) -> None:
            self.upstream = "http://127.0.0.1:9999"
            self.log_handle_closed = False

        def start(self):
            raise RuntimeError("unexpected startup failure")

        def stop(self) -> None:
            stopped.append("stopped")
            self.log_handle_closed = True

    monkeypatch.setattr("vcatcher.capture.proxy.MitmProxy", FakeMitm)
    session = _session(settings, store, use_proxy=True)
    with pytest.raises(RuntimeError, match="unexpected startup failure"):
        session._start_proxy()
    assert stopped == ["stopped"]


def test_backend_event_redacts_upstream_credentials(settings, store) -> None:
    class FakeProxy:
        upstream = "http://alice:s3cret@127.0.0.1:7897"
        proxy_url = "http://127.0.0.1:8081"

    session = _session(settings, store)
    session._emit_backends(FakeProxy(), None)
    events = session.snapshot()["events"]
    messages = [event["message"] for event in events]
    assert any("代理链已启用" in message for message in messages)
    assert "s3cret" not in " ".join(messages) and "alice:" not in " ".join(messages)
    assert any("***@" in message for message in messages)
