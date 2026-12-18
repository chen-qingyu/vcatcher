"""Tasks reused across pages keep their first owner and accept signals from all pages."""

from vcatcher.capture.cdp import MediaObservation
from vcatcher.capture.detector import MediaDetector
from vcatcher.capture.injector import _from_payload
from vcatcher.models import MediaKind, TaskStatus

PAGE_A = "https://site.example/a"
PAGE_B = "https://site.example/b"


class FakeFetcher:
    def __init__(self, responses: dict[str, str]) -> None:
        self.responses = responses

    def fetch(self, url: str, _headers: dict[str, str]) -> str:
        return self.responses[url]


def test_shared_direct_url_keeps_owner_title_and_collects_both_pages(store, settings) -> None:
    url = "https://cdn.example.com/shared/movie.mp4"
    detector = MediaDetector(store, settings)
    first = detector.handle(
        MediaObservation(url=url, kind=MediaKind.MP4, page_url=PAGE_A, title="A 标题", headers={})
    )
    second = detector.handle(
        MediaObservation(url=url, kind=MediaKind.MP4, page_url=PAGE_B, title="B 标题", headers={})
    )
    assert first is not None and second is not None and first.id == second.id
    stored = store.get_task(first.id)
    assert stored is not None
    assert stored.page_url == PAGE_A and stored.title == "A 标题"
    assert stored.extra["page_urls"] == [PAGE_A, PAGE_B]
    assert [task.id for task in detector._page_tasks(PAGE_A)] == [first.id]
    assert [task.id for task in detector._page_tasks(PAGE_B)] == [first.id]
    assert [task.id for task in store.tasks_for_page(PAGE_A)] == [first.id]
    assert [task.id for task in store.tasks_for_page(PAGE_B)] == [first.id]
    assert [task.id for task in store.tasks_for_page("https://site.example/other")] == []

    snapshot = _from_payload({"elements": [{"tag": "video", "src": url, "duration": 120.0}]})
    assert snapshot is not None
    touched = detector.ingest_probe(snapshot, PAGE_B)
    assert [task.id for task in touched] == [first.id]
    updated = store.get_task(first.id)
    assert updated is not None and updated.extra["probe_duration"] == 120.0
    assert updated.page_url == PAGE_A and updated.title == "A 标题"
    # A fresh detector rebuilds page membership from the stored association.
    restarted = MediaDetector(store, settings)
    assert restarted._belongs_to_page(updated, PAGE_B) is True


def test_shared_hls_variant_keeps_master_owner_and_associates_second_page(store, settings) -> None:
    base = "https://cdn.example.com/shared-hls/"
    master_url = base + "master.m3u8"
    low_url = base + "low/index.m3u8"
    high_url = base + "high/index.m3u8"
    master = (
        "#EXTM3U\n"
        "#EXT-X-STREAM-INF:BANDWIDTH=1000,RESOLUTION=320x240\nlow/index.m3u8\n"
        "#EXT-X-STREAM-INF:BANDWIDTH=2000,RESOLUTION=1280x720\nhigh/index.m3u8\n"
    )
    media = "#EXTM3U\n#EXT-X-TARGETDURATION:4\n#EXTINF:4.0,\nseg.ts\n#EXT-X-ENDLIST\n"
    detector = MediaDetector(
        store,
        settings,
        fetcher=FakeFetcher({master_url: master, low_url: media, high_url: media}),
    )
    task = detector.handle(
        MediaObservation(url=master_url, kind=MediaKind.HLS, page_url=PAGE_A, title="A HLS", headers={})
    )
    assert task is not None and task.status is TaskStatus.READY
    merged = detector.handle(
        MediaObservation(url=low_url, kind=MediaKind.HLS, page_url=PAGE_B, title="B HLS", headers={})
    )
    assert merged is not None and merged.id == task.id
    stored = store.get_task(task.id)
    assert stored is not None
    assert stored.page_url == PAGE_A and stored.title == "A HLS"
    assert stored.extra["page_urls"] == [PAGE_A, PAGE_B]
    assert low_url in stored.extra["alt_renditions"]
    assert [item.id for item in detector._page_manifest_tasks(PAGE_B)] == [task.id]
    assert [item.id for item in store.tasks_for_page(PAGE_B)] == [task.id]
    assert len(store.list_tasks(kind="hls")) == 1
