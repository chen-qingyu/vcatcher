"""Wrapped-manifest candidates are verified before a task is created."""

from vcatcher.capture.cdp import MediaObservation
from vcatcher.capture.detector import MediaDetector
from vcatcher.models import MediaKind, TaskStatus


class FakeFetcher:
    def __init__(self, text: str) -> None:
        self.text = text
        self.requests: list[str] = []

    def fetch(self, url: str, _headers: dict[str, str]) -> str:
        self.requests.append(url)
        return self.text


def _observation(url: str) -> MediaObservation:
    return MediaObservation(
        url=url,
        kind=MediaKind.HLS,
        mime="image/png",
        page_url="https://site.example/watch/wrapped",
        headers={"referer": "https://site.example/watch/wrapped"},
    )


def test_non_manifest_body_at_wrapped_lookalike_creates_no_task(store, settings) -> None:
    fetcher = FakeFetcher("this is a regular thumbnail or segment")
    detector = MediaDetector(store, settings, fetcher=fetcher)
    url = "https://other.example/api/hls/abc123"

    assert detector.handle(_observation(url)) is None
    assert store.list_tasks() == []
    assert fetcher.requests == [url]


def test_verified_wrapped_manifest_is_enriched_without_second_fetch(store, settings) -> None:
    url = "https://rou.video/api/hls/video-id"
    playlist = "#EXTM3U\n#EXT-X-TARGETDURATION:4\n#EXTINF:4,\nseg1.ts\n#EXT-X-ENDLIST\n"
    fetcher = FakeFetcher(playlist)
    detector = MediaDetector(store, settings, fetcher=fetcher)

    task = detector.handle(_observation(url))

    assert task is not None and task.status is TaskStatus.READY
    assert task.segment_count == 1
    assert task.segments[0].url == "https://rou.video/api/hls/seg1.ts"
    assert task.duration_seconds == 4.0
    assert fetcher.requests == [url]
