"""Probe updates reach automatic downloads, including DRM-marked tasks."""

from types import SimpleNamespace

from vcatcher.capture.cdp import MediaObservation
from vcatcher.capture.detector import MediaDetector
from vcatcher.capture.injector import _from_payload
from vcatcher.capture.session import CaptureOptions, CaptureSession, _PageWatcher
from vcatcher.download.auto import AutoDownloader
from vcatcher.models import MediaKind, TaskStatus

PAGE = "https://site.example/watch/probe"


class _FakePage:
    url = PAGE

    def title(self) -> str:
        return "探针测试"


class _FakeSniffer:
    current_page_url = ""
    current_title = ""

    def drain(self) -> list[MediaObservation]:
        return []


def _fake_pipeline(monkeypatch, runs: list[str]) -> None:
    class FakePipeline:
        def __init__(self, _store, _settings, on_progress=None) -> None:
            pass

        def run(self, fresh):
            runs.append(fresh.id)
            return SimpleNamespace(task=fresh, output=None)

    monkeypatch.setattr("vcatcher.download.auto.TaskPipeline", FakePipeline)


def _sample_probe(  # noqa: PLR0913, PLR0917 - test helper wires the five collaborators together
    settings, store, detector, auto, snapshot, monkeypatch
) -> CaptureSession:
    monkeypatch.setattr("vcatcher.capture.injector.read_snapshot", lambda _target: snapshot)
    session = CaptureSession(settings, store, CaptureOptions(url=PAGE))
    ctx = SimpleNamespace(detector=detector, auto=auto, reported=set())
    watcher = _PageWatcher(page=_FakePage(), sniffer=_FakeSniffer(), next_probe_at=0.0)
    session._sample_watcher(ctx, watcher, now=1.0)
    return session


def _direct_task(detector: MediaDetector, *, size: int | None):
    task = detector.handle(
        MediaObservation(
            url="https://cdn.example.com/probe/movie.mp4",
            kind=MediaKind.MP4,
            mime="video/mp4",
            page_url=PAGE,
            title="探针测试",
            size_bytes=size,
            headers={"referer": PAGE},
        )
    )
    assert task is not None and task.status is TaskStatus.READY
    return task


def test_probe_duration_puts_previously_rejected_direct_file_into_auto(settings, store, monkeypatch) -> None:
    runs: list[str] = []
    _fake_pipeline(monkeypatch, runs)
    detector = MediaDetector(store, settings)
    task = _direct_task(detector, size=100_000)  # below 3 MiB and unknown duration
    events = []
    auto = AutoDownloader(store, settings, settle=0.0, on_event=events.append)
    auto.offer(task)
    assert task.page_url not in auto._candidates

    snapshot = _from_payload({"elements": [{"tag": "video", "src": task.url, "duration": 120.0}]})
    assert snapshot is not None
    _sample_probe(settings, store, detector, auto, snapshot, monkeypatch)

    stored = store.get_task(task.id)
    assert stored is not None and stored.extra["probe_duration"] == 120.0
    assert task.id in auto._candidates[task.page_url]

    auto.tick()
    assert auto.finish() == 0
    assert runs == [task.id]
    assert [event.kind for event in events] == ["started", "finished"]


def test_probe_marks_then_downloads_already_queued_task_as_drm(settings, store, monkeypatch) -> None:
    runs: list[str] = []
    _fake_pipeline(monkeypatch, runs)
    detector = MediaDetector(store, settings)
    task = _direct_task(detector, size=4 * 1024 * 1024)
    events = []
    auto = AutoDownloader(store, settings, settle=60.0, on_event=events.append)
    auto.offer(task)
    assert task.id in auto._candidates[task.page_url]

    snapshot = _from_payload({"drm": {"supported": ["com.widevine.alpha"]}})
    assert snapshot is not None
    _sample_probe(settings, store, detector, auto, snapshot, monkeypatch)

    stored = store.get_task(task.id)
    assert stored is not None and stored.extra["drm"] is True
    assert stored.id in auto._candidates[task.page_url]
    # Simulate the settle window having elapsed; the DRM-marked candidate still starts.
    auto._deadlines[task.page_url] = 0.0
    auto.tick()
    assert auto.finish() == 0
    assert runs == [task.id]
    assert events[-1].kind == "finished"
    assert events[-1].task.extra.get("drm") is True


def test_probe_with_only_drm_mark_still_offers_pre_marked_task(settings, store, monkeypatch) -> None:
    runs: list[str] = []
    _fake_pipeline(monkeypatch, runs)
    detector = MediaDetector(store, settings)
    task = _direct_task(detector, size=4 * 1024 * 1024)
    snapshot = _from_payload({"drm": {"supported": ["com.widevine.alpha"]}})
    assert snapshot is not None
    # A task already marked DRM must not be vetoed at offer time.
    touched = detector.ingest_probe(snapshot, PAGE, "探针测试")
    assert touched and touched[0].extra["drm"] is True
    events = []
    auto = AutoDownloader(store, settings, settle=0.0, on_event=events.append)
    auto.offer(touched[0])
    auto.tick()
    assert auto.finish() == 0
    assert runs == [task.id]
    assert [event.kind for event in events] == ["started", "finished"]
