"""Capture units: CDP event handling, page-probe parsing and media detection."""

from typing import TypedDict, Unpack

import httpx
import pytest

from vcatcher.capture.cdp import MediaObservation, NetworkSniffer
from vcatcher.capture.detector import MediaDetector, _parse_cookie_header, _prepare_headers
from vcatcher.capture.injector import _from_payload
from vcatcher.models import MediaKind, TaskStatus

# --------------------------------------------------------------------------
# CDP sniffer
# --------------------------------------------------------------------------


def request(
    sniffer: NetworkSniffer,
    request_id: str,
    url: str,
    *,
    resource_type: str = "Media",
    headers: dict[str, str] | None = None,
) -> None:
    sniffer.on_request(
        {
            "requestId": request_id,
            "type": resource_type,
            "request": {
                "url": url,
                "headers": headers
                if headers is not None
                else {"User-Agent": "UA/1.0", "Referer": "https://site/watch"},
            },
        }
    )


class _ResponseOptions(TypedDict, total=False):
    status: int
    headers: dict[str, str]


def respond(
    sniffer: NetworkSniffer,
    request_id: str,
    url: str,
    mime: str,
    **options: Unpack[_ResponseOptions],
) -> None:
    headers = options.get("headers")
    sniffer.on_response(
        {
            "requestId": request_id,
            "response": {
                "url": url,
                "mimeType": mime,
                "status": options.get("status", 200),
                "headers": headers if headers is not None else {"Content-Length": "4096"},
            },
        }
    )


def test_hls_observation_carries_headers_cookies_and_size() -> None:
    sniffer = NetworkSniffer()
    sniffer.current_page_url = "https://site.example/watch"
    sniffer.current_title = "示例页面"

    request(sniffer, "1", "https://cdn.example.com/v/index.m3u8")
    sniffer.on_extra_info({"requestId": "1", "headers": {"Cookie": "sid=abc; lang=zh"}})
    respond(sniffer, "1", "https://cdn.example.com/v/index.m3u8", "application/vnd.apple.mpegurl")

    items = sniffer.drain()
    assert len(items) == 1
    obs = items[0]
    assert obs.kind is MediaKind.HLS
    assert obs.size_bytes == 4096
    assert obs.headers["cookie"] == "sid=abc; lang=zh"
    assert obs.headers["referer"] == "https://site/watch"
    assert obs.page_url == "https://site.example/watch"
    assert obs.title == "示例页面"
    assert sniffer.drain() == []


def test_partial_response_does_not_report_a_media_size() -> None:
    sniffer = NetworkSniffer()
    request(sniffer, "1", "https://cdn.example.com/v/clip.mp4")
    respond(sniffer, "1", "https://cdn.example.com/v/clip.mp4", "video/mp4", status=206)

    items = sniffer.drain()
    assert len(items) == 1
    assert items[0].size_bytes is None


def test_extensionless_stream_detected_from_mime() -> None:
    sniffer = NetworkSniffer(sniff_all=True)
    request(sniffer, "1", "https://cdn.example.com/hls/live.php?ch=1", resource_type="XHR")
    respond(sniffer, "1", "https://cdn.example.com/hls/live.php?ch=1", "video/mp4")

    assert [item.kind for item in sniffer.drain()] == [MediaKind.MP4]


def test_strict_mode_skips_extensionless_xhr() -> None:
    sniffer = NetworkSniffer(sniff_all=False)
    request(sniffer, "1", "https://cdn.example.com/api/data", resource_type="XHR")
    respond(sniffer, "1", "https://cdn.example.com/api/data", "video/mp4")
    assert sniffer.drain() == []
    assert sniffer.pending_count == 0


def test_noise_requests_are_not_emitted() -> None:
    sniffer = NetworkSniffer()

    # Static assets are filtered on the request side.
    request(sniffer, "1", "https://site/logo.png", resource_type="Image")
    respond(sniffer, "1", "https://site/logo.png", "image/png")
    request(sniffer, "2", "https://site/app.js", resource_type="Script")
    request(sniffer, "3", "https://site/app.css", resource_type="Stylesheet")

    # Media responses that failed or carried no body are dropped on the response side.
    request(sniffer, "4", "https://cdn.example.com/v/a.mp4")
    respond(sniffer, "4", "https://cdn.example.com/v/a.mp4", "video/mp4", status=403)
    request(sniffer, "5", "https://cdn.example.com/v/b.mp4")
    respond(sniffer, "5", "https://cdn.example.com/v/b.mp4", "video/mp4", status=304)

    assert sniffer.drain() == []
    assert sniffer.pending_count == 0


def test_blob_urls_are_tagged() -> None:
    sniffer = NetworkSniffer()
    request(sniffer, "1", "blob:https://site.example/9a7f-11")
    respond(sniffer, "1", "blob:https://site.example/9a7f-11", "video/mp4")

    items = sniffer.drain()
    assert len(items) == 1
    assert items[0].kind is MediaKind.BLOB
    assert items[0].source == "blob"


def test_loading_finished_emits_for_cached_media_missed_at_response() -> None:
    sniffer = NetworkSniffer()
    request(sniffer, "1", "https://cdn.example.com/v/movie.mp4")

    sniffer.on_loading_finished({"requestId": "1", "encodedDataLength": 2048})
    items = sniffer.drain()
    assert len(items) == 1
    assert items[0].kind is MediaKind.MP4
    assert items[0].size_bytes == 2048

    # Already emitted at response time -> no duplicate.
    request(sniffer, "2", "https://cdn.example.com/v/other.mp4")
    respond(sniffer, "2", "https://cdn.example.com/v/other.mp4", "video/mp4")
    sniffer.on_loading_finished({"requestId": "2", "encodedDataLength": 999})
    assert len(sniffer.drain()) == 1


def test_pseudo_headers_are_dropped() -> None:
    sniffer = NetworkSniffer()
    request(
        sniffer,
        "1",
        "https://cdn.example.com/v/a.mp3",
        headers={":authority": "cdn.example.com", "User-Agent": "UA", "Range": "bytes=0-"},
    )
    respond(sniffer, "1", "https://cdn.example.com/v/a.mp3", "audio/mpeg")

    obs = sniffer.drain()[0]
    assert ":authority" not in obs.headers
    assert obs.headers["user-agent"] == "UA"
    assert obs.kind is MediaKind.AUDIO


# --------------------------------------------------------------------------
# page probe payloads
# --------------------------------------------------------------------------

PROBE_PAYLOAD = {
    "version": 1,
    "sources": {
        "ms1": {
            "mimeTypes": ['video/mp4; codecs="avc1.42E01E"', 'audio/mp4; codecs="mp4a.40.2"'],
            "sourceBuffers": 2,
        }
    },
    "blobs": {
        "blob:https://site.example/abc": {"type": "", "size": None, "mseId": "ms1", "revoked": False},
        "blob:https://site.example/def": {"type": "video/mp4", "size": 1234, "mseId": None, "revoked": True},
    },
    "append": {"total": 1048576, "count": 16, "byMime": {}},
    "elements": [
        {
            "tag": "video",
            "src": "blob:https://site.example/abc",
            "currentSrc": "blob:https://site.example/abc",
            "readyState": 4,
            "paused": False,
            "duration": 634.5,
            "width": 1920,
            "height": 1080,
            "hasMediaKeys": False,
            "buffered": [[0, 12.5]],
        },
        {
            "tag": "video",
            "src": "",
            "currentSrc": "",
            "readyState": 0,
            "paused": True,
            "duration": None,
            "width": 0,
            "height": 0,
            "hasMediaKeys": True,
        },
    ],
    "drm": {
        "keySystems": ["com.widevine.alpha"],
        "supported": ["com.widevine.alpha"],
        "encrypted": [],
        "mediaKeys": 0,
    },
}


def test_probe_payload_parses_mse_blobs_elements_and_drm() -> None:
    snapshot = _from_payload(PROBE_PAYLOAD)
    assert snapshot is not None
    assert snapshot.has_mse is True
    assert snapshot.appended_bytes == 1048576
    assert snapshot.appended_count == 16
    assert len(snapshot.codecs) == 2
    assert snapshot.sources["ms1"].source_buffers == 2

    assert set(snapshot.mse_blobs) == {"blob:https://site.example/abc"}
    assert snapshot.blobs["blob:https://site.example/def"].revoked is True
    assert snapshot.blobs["blob:https://site.example/abc"].is_media_source is True

    playing = snapshot.playing_elements
    assert len(playing) == 1
    assert playing[0].width == 1920 and playing[0].duration == 634.5
    assert snapshot.elements[1].has_media_keys is True
    assert snapshot.blob_urls_for_elements() == {"blob:https://site.example/abc"}
    assert snapshot.drm_signals == ["com.widevine.alpha"]


@pytest.mark.parametrize("payload", [None, "text"])
def test_probe_payload_rejects_non_objects(payload: object) -> None:
    """A missing/unparsable snapshot is reported as None, not as empty data."""
    assert _from_payload(payload) is None


@pytest.mark.parametrize(
    "payload",
    [{}, {"sources": None, "blobs": [], "elements": "x", "drm": 1}],
)
def test_probe_payload_tolerates_malformed_sections(payload: dict[str, object]) -> None:
    snapshot = _from_payload(payload)
    assert snapshot is not None
    assert snapshot.sources == {}
    assert snapshot.blobs == {}
    assert snapshot.elements == []
    assert snapshot.drm_signals == []
    assert snapshot.has_mse is False


def test_clearkey_and_encrypted_are_drm_signals() -> None:
    snapshot = _from_payload(
        {
            "sources": {},
            "drm": {
                "keySystems": ["org.w3.clearkey"],
                "supported": ["org.w3.clearkey"],
                "encrypted": [{"initDataType": "cenc", "tag": "VIDEO", "src": "blob:x"}],
                "mediaKeys": 1,
            },
        }
    )
    assert snapshot is not None
    assert "org.w3.clearkey" in snapshot.drm_signals
    assert "encrypted" in snapshot.drm_signals
    assert "mediaKeys" in snapshot.drm_signals

    # An unknown key system is not a DRM signal by itself.
    plain = _from_payload({"drm": {"keySystems": ["com.example.none"], "supported": []}})
    assert plain is not None and plain.drm_signals == []


# --------------------------------------------------------------------------
# detector
# --------------------------------------------------------------------------

MASTER = """#EXTM3U
#EXT-X-STREAM-INF:BANDWIDTH=900000,RESOLUTION=640x360
low/index.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=2500000,RESOLUTION=1280x720
high/index.m3u8
"""

MEDIA_PLAYLIST = """#EXTM3U
#EXT-X-TARGETDURATION:4
#EXTINF:4.0,
seg1.ts
#EXTINF:4.0,
seg2.ts
#EXT-X-ENDLIST
"""

MPD = """<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" mediaPresentationDuration="PT8S">
  <Period>
    <AdaptationSet contentType="video" mimeType="video/mp4">
      <SegmentTemplate timescale="1" duration="4" media="v-$Number$.m4s" initialization="v-init.mp4"/>
      <Representation id="v1" bandwidth="1000000" width="1280" height="720"/>
    </AdaptationSet>
    <AdaptationSet contentType="audio" mimeType="audio/mp4">
      <Representation id="a1" bandwidth="128000">
        <SegmentTemplate timescale="1" duration="4" media="a-$Number$.m4s" initialization="a-init.mp4"/>
      </Representation>
    </AdaptationSet>
  </Period>
</MPD>"""

DRM_MANIFEST = """<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" mediaPresentationDuration="PT4S">
  <Period>
    <AdaptationSet contentType="video" mimeType="video/mp4">
      <ContentProtection schemeIdUri="urn:mpeg:dash:mp4protection:2011" value="cenc"/>
      <SegmentTemplate timescale="1" duration="4" media="v-$Number$.m4s"/>
      <Representation id="v1" bandwidth="1000"/>
    </AdaptationSet>
  </Period>
</MPD>"""


class FakeFetcher:
    def __init__(self, responses: dict[str, str] | None = None) -> None:
        self.responses = responses or {}
        self.requests: list[tuple[str, dict[str, str]]] = []

    def fetch(self, url: str, headers: dict[str, str]) -> str:
        self.requests.append((url, dict(headers)))
        if url not in self.responses:
            raise httpx.ConnectError(f"cannot fetch {url}")
        return self.responses[url]


class _ObservationOptions(TypedDict, total=False):
    mime: str
    page: str
    size: int | None
    headers: dict[str, str]
    source: str


def observation(
    url: str,
    kind: MediaKind,
    **options: Unpack[_ObservationOptions],
) -> MediaObservation:
    headers = options.get("headers")
    return MediaObservation(
        url=url,
        kind=kind,
        mime=options.get("mime", ""),
        page_url=options.get("page", "https://site.example/watch"),
        title="示例页面",
        size_bytes=options.get("size"),
        headers=headers
        if headers is not None
        else {"user-agent": "UA/1.0", "referer": "https://site.example/"},
        source=options.get("source", "cdp"),
    )


def hls_fetcher() -> FakeFetcher:
    return FakeFetcher(
        {
            "https://cdn.example.com/v/master.m3u8": MASTER,
            "https://cdn.example.com/v/high/index.m3u8": MEDIA_PLAYLIST,
            "https://cdn.example.com/v/low/index.m3u8": MEDIA_PLAYLIST,
        }
    )


def test_hls_master_is_enriched_and_variant_merges(store, settings) -> None:
    fetcher = hls_fetcher()
    detector = MediaDetector(store, settings, fetcher=fetcher)
    task = detector.handle(observation("https://cdn.example.com/v/master.m3u8", MediaKind.HLS))

    assert task is not None
    assert task.status is TaskStatus.READY
    assert task.segment_count == 2
    assert task.duration_seconds == 8.0
    assert "1280x720" in str(task.extra["variant"])
    assert task.segments[0].url == "https://cdn.example.com/v/high/seg1.ts"
    assert fetcher.requests[0][1]["referer"] == "https://site.example/"

    # The media playlist the page requested separately belongs to the master task.
    again = detector.handle(observation("https://cdn.example.com/v/high/index.m3u8", MediaKind.HLS))
    assert again is not None and again.id == task.id
    assert len(store.list_tasks(kind="hls")) == 1


def test_alternate_rendition_merges_into_master_task(store, settings) -> None:
    detector = MediaDetector(store, settings, fetcher=hls_fetcher())
    master = detector.handle(observation("https://cdn.example.com/v/master.m3u8", MediaKind.HLS))
    assert master is not None

    # A player may start on a rendition other than the one we picked.
    low_url = "https://cdn.example.com/v/low/index.m3u8"
    merged = detector.handle(observation(low_url, MediaKind.HLS, size=3600))

    assert merged is not None and merged.id == master.id
    assert low_url in merged.extra["alt_renditions"]
    assert merged.size_bytes is None  # playlist bytes never become media size
    assert len(store.list_tasks(kind="hls")) == 1

    # A fresh session (new detector, same database) must not duplicate it either.
    second = MediaDetector(store, settings, fetcher=hls_fetcher())
    again = second.handle(observation(low_url, MediaKind.HLS))
    assert again is not None and again.id == master.id
    assert len(store.list_tasks(kind="hls")) == 1


def test_dash_is_enriched_with_audio_track(store, settings) -> None:
    fetcher = FakeFetcher({"https://cdn.example.com/v/stream.mpd": MPD})
    detector = MediaDetector(store, settings, fetcher=fetcher)
    task = detector.handle(
        observation("https://cdn.example.com/v/stream.mpd", MediaKind.DASH, mime="application/dash+xml")
    )

    assert task is not None
    assert task.status is TaskStatus.READY
    assert [seg.url for seg in task.segments] == [
        "https://cdn.example.com/v/v-1.m4s",
        "https://cdn.example.com/v/v-2.m4s",
    ]
    assert task.extra["init_url"] == "https://cdn.example.com/v/v-init.mp4"
    audio = task.extra["audio"]
    assert [segment["url"] for segment in audio["segments"]] == [
        "https://cdn.example.com/v/a-1.m4s",
        "https://cdn.example.com/v/a-2.m4s",
    ]
    assert audio["segments"][0]["duration"] == 4.0
    assert "720" in str(task.extra["representation"])


def test_duplicate_observations_update_single_task(store, settings) -> None:
    detector = MediaDetector(store, settings, fetcher=FakeFetcher())
    url = "https://cdn.example.com/v/movie.mp4"

    first = detector.handle(observation(url, MediaKind.MP4, size=1024))
    second = detector.handle(observation(url, MediaKind.MP4, size=2048, headers={"cookie": "sid=xyz"}))

    assert first is not None and second is not None
    assert first.id == second.id
    tasks = store.list_tasks()
    assert len(tasks) == 1
    assert tasks[0].size_bytes == 2048
    assert tasks[0].cookies == {"sid": "xyz"}
    assert tasks[0].status is TaskStatus.READY


def test_fragments_of_known_manifest_are_ignored(store, settings) -> None:
    detector = MediaDetector(store, settings, fetcher=hls_fetcher())
    detector.handle(observation("https://cdn.example.com/v/master.m3u8", MediaKind.HLS))

    assert detector.handle(observation("https://cdn.example.com/v/high/seg1.ts", MediaKind.TS)) is None
    assert len(store.list_tasks()) == 1

    # A standalone .ts on another page is still captured.
    standalone = detector.handle(
        observation(
            "https://other.example.com/clip.ts",
            MediaKind.TS,
            page="https://other.example.com/page",
        )
    )
    assert standalone is not None
    assert len(store.list_tasks()) == 2


def test_hls_fmp4_chunks_of_known_manifest_are_ignored(store, settings) -> None:
    detector = MediaDetector(store, settings, fetcher=hls_fetcher())
    detector.handle(observation("https://cdn.example.com/v/master.m3u8", MediaKind.HLS))

    assert (
        detector.handle(
            observation("https://cdn.example.com/v/259766185_240p_h264_849_ab.mp4", MediaKind.MP4)
        )
        is None
    )
    assert (
        detector.handle(
            observation("https://cdn.example.com/v/259766185_240p_h264_init_ab.mp4", MediaKind.MP4)
        )
        is None
    )
    # A normal standalone mp4 on the same page is still a real task.
    movie = detector.handle(observation("https://cdn.example.com/v/movie.mp4", MediaKind.MP4))
    assert movie is not None
    assert len(store.list_tasks()) == 2


def test_page_duration_is_not_applied_to_ads_or_playlists(store, settings) -> None:
    detector = MediaDetector(store, settings, fetcher=hls_fetcher())
    ad = detector.handle(observation("https://cdn.example.com/v/ad.mp4", MediaKind.MP4, size=150_000))
    movie = detector.handle(
        observation("https://cdn.example.com/v/movie.mp4", MediaKind.MP4, size=9 * 1024 * 1024)
    )
    playlist = detector.handle(observation("https://cdn.example.com/v/master.m3u8", MediaKind.HLS))
    assert ad is not None and movie is not None and playlist is not None

    snapshot = _from_payload(
        {"elements": [{"tag": "video", "src": "https://cdn.example.com/v/movie.mp4", "duration": 7119.0}]}
    )
    assert snapshot is not None
    detector.ingest_probe(snapshot, "https://site.example/watch")

    # A 150 KB file cannot be the two-hour page video.
    assert "probe_duration" not in store.get_task(ad.id).extra  # type: ignore[union-attr]
    # The real direct file still learns it, which auto-download needs.
    assert store.get_task(movie.id).extra["probe_duration"] == 7119.0  # type: ignore[union-attr]
    # The manifest already knows its own (8s) length.
    assert "probe_duration" not in store.get_task(playlist.id).extra  # type: ignore[union-attr]


def test_page_duration_is_bound_to_the_element_url_and_can_update(store, settings) -> None:
    detector = MediaDetector(store, settings, fetcher=FakeFetcher())
    ad = detector.handle(observation("https://cdn.example.com/v/ad.mp4", MediaKind.MP4))
    movie = detector.handle(observation("https://cdn.example.com/v/movie.mp4", MediaKind.MP4))
    assert ad is not None and movie is not None

    first = _from_payload({"elements": [{"tag": "video", "src": movie.url, "duration": 7119.0}]})
    assert first is not None
    detector.ingest_probe(first, movie.page_url)
    assert "probe_duration" not in store.get_task(ad.id).extra  # type: ignore[union-attr]
    assert store.get_task(movie.id).extra["probe_duration"] == 7119.0  # type: ignore[union-attr]

    # The player can revise duration after metadata loads; the latest value wins.
    later = _from_payload({"elements": [{"tag": "video", "src": movie.url, "duration": 7250.5}]})
    assert later is not None
    detector.ingest_probe(later, movie.page_url)
    assert store.get_task(movie.id).extra["probe_duration"] == 7250.5  # type: ignore[union-attr]
    assert "probe_duration" not in store.get_task(ad.id).extra  # type: ignore[union-attr]


def test_hls_init_map_byte_range_is_preserved(store, settings) -> None:
    manifest = """#EXTM3U
#EXT-X-VERSION:7
#EXT-X-TARGETDURATION:4
#EXT-X-MAP:URI="media.mp4",BYTERANGE="720@0"
#EXTINF:4,
seg1.m4s
#EXT-X-ENDLIST
"""
    fetcher = FakeFetcher({"https://cdn.example.com/v/index.m3u8": manifest})
    detector = MediaDetector(store, settings, fetcher=fetcher)
    task = detector.handle(observation("https://cdn.example.com/v/index.m3u8", MediaKind.HLS))

    assert task is not None
    assert task.extra["init_url"] == "https://cdn.example.com/v/media.mp4"
    assert task.extra["init_range"] == [0, 719]


def test_enrich_failure_keeps_task_for_retry(store, settings) -> None:
    detector = MediaDetector(store, settings, fetcher=FakeFetcher())
    task = detector.handle(observation("https://cdn.example.com/v/master.m3u8", MediaKind.HLS))

    assert task is not None
    assert task.status is TaskStatus.DISCOVERED
    assert task.extra["enrich_failed"] is True
    logs = store.logs(task.id)
    assert any("解析播放列表失败" in entry["message"] for entry in logs)


def test_drm_manifest_is_flagged_but_still_attempted(store, settings) -> None:
    fetcher = FakeFetcher({"https://cdn.example.com/v/drm.mpd": DRM_MANIFEST})
    detector = MediaDetector(store, settings, fetcher=fetcher)
    task = detector.handle(observation("https://cdn.example.com/v/drm.mpd", MediaKind.DASH))

    assert task is not None
    assert task.extra["drm"] is True
    assert task.status is TaskStatus.READY


def test_blob_is_recorded_once_and_not_downloadable(store, settings) -> None:
    detector = MediaDetector(store, settings, fetcher=FakeFetcher())
    obs = observation("blob:https://site.example/9a7f", MediaKind.BLOB, mime="video/mp4", source="blob")

    first = detector.handle(obs)
    second = detector.handle(obs)

    assert first is not None and second is not None
    assert first.id == second.id
    assert first.status is TaskStatus.SKIPPED
    assert first.extra["downloadable"] is False
    assert len(store.list_tasks()) == 1


def test_callbacks_fire_on_new_task(store, settings) -> None:
    new_ids: list[str] = []
    fetcher = FakeFetcher({"https://cdn.example.com/v/stream.mpd": MPD})
    detector = MediaDetector(store, settings, fetcher=fetcher, on_new=lambda task: new_ids.append(task.id))
    task = detector.handle(observation("https://cdn.example.com/v/stream.mpd", MediaKind.DASH))

    assert task is not None
    assert new_ids == [task.id]
    assert detector.session_ids == [task.id]


def test_probe_mse_blob_without_manifest_creates_placeholder(store, settings) -> None:
    detector = MediaDetector(store, settings, fetcher=FakeFetcher())
    snapshot = _from_payload(
        {
            "sources": {"ms1": {"mimeTypes": ['video/mp4; codecs="avc1.42E01E"'], "sourceBuffers": 1}},
            "blobs": {"blob:https://site.example/abc": {"mseId": "ms1", "type": "", "size": None}},
            "append": {"total": 524288, "count": 8},
            "elements": [
                {
                    "tag": "video",
                    "src": "blob:https://site.example/abc",
                    "currentSrc": "blob:https://site.example/abc",
                    "paused": False,
                    "duration": 120.0,
                    "width": 1280,
                    "height": 720,
                }
            ],
        }
    )
    assert snapshot is not None

    touched = detector.ingest_probe(snapshot, "https://site.example/watch", "示例页面")
    assert len(touched) == 1
    task = touched[0]

    assert task.kind is MediaKind.BLOB
    assert task.source == "mse"
    assert task.status is TaskStatus.SKIPPED
    assert task.extra["downloadable"] is False
    assert task.extra["mse"] is True
    assert task.extra["mse_codecs"] == ['video/mp4; codecs="avc1.42E01E"']
    assert task.extra["mse_appended_bytes"] == 524288
    assert task.extra["mse_resolution"] == [1280, 720]
    assert task.extra["mse_duration"] == 120.0
    assert detector.session_ids == [task.id]

    # Polling the probe repeatedly must not create duplicates.
    assert detector.ingest_probe(snapshot, "https://site.example/watch") == []
    assert len(store.list_tasks()) == 1


def test_probe_mse_blob_annotates_existing_manifest_task(store, settings) -> None:
    detector = MediaDetector(store, settings, fetcher=hls_fetcher())
    task = detector.handle(observation("https://cdn.example.com/v/master.m3u8", MediaKind.HLS))
    assert task is not None

    snapshot = _from_payload(
        {
            "sources": {"ms1": {"mimeTypes": ['video/mp4; codecs="avc1.4d401f"'], "sourceBuffers": 1}},
            "blobs": {"blob:https://site.example/zzz": {"mseId": "ms1"}},
            "append": {"total": 1024, "count": 2},
        }
    )
    assert snapshot is not None

    touched = detector.ingest_probe(snapshot, task.page_url)
    assert len(touched) == 1
    assert touched[0].id == task.id
    assert touched[0].extra["mse"] is True
    assert touched[0].extra["mse_blob"] == "blob:https://site.example/zzz"
    # No placeholder blob task is created when the real stream is already known.
    assert len(store.list_tasks()) == 1


def test_probe_placeholder_is_absorbed_by_later_manifest(store, settings) -> None:
    """The probe often fires before the manifest arrives; keep only the useful task."""
    detector = MediaDetector(store, settings, fetcher=hls_fetcher())
    snapshot = _from_payload(
        {
            "sources": {"ms1": {"mimeTypes": ['video/mp4; codecs="avc1.4d401f"'], "sourceBuffers": 1}},
            "blobs": {"blob:https://site.example/early": {"mseId": "ms1"}},
        }
    )
    assert snapshot is not None
    placeholder = detector.ingest_probe(snapshot, "https://site.example/watch")
    assert len(placeholder) == 1 and placeholder[0].source == "mse"

    task = detector.handle(observation("https://cdn.example.com/v/master.m3u8", MediaKind.HLS))
    assert task is not None

    assert task.extra["mse"] is True
    assert task.extra["mse_blob"] == "blob:https://site.example/early"
    assert store.get_task(placeholder[0].id) is None  # placeholder removed
    assert detector.session_ids == [task.id]
    assert len(store.list_tasks()) == 1

    # A later poll annotates the surviving task instead of reviving the blob.
    again = detector.ingest_probe(snapshot, "https://site.example/watch")
    assert [item.id for item in again] == [task.id]
    assert len(store.list_tasks()) == 1


def test_probe_drm_marks_tasks(store, settings) -> None:
    detector = MediaDetector(store, settings, fetcher=FakeFetcher())
    existing = detector.handle(observation("https://cdn.example.com/v/a.mp4", MediaKind.MP4))
    assert existing is not None

    snapshot = _from_payload({"drm": {"supported": ["com.widevine.alpha"]}})
    assert snapshot is not None

    touched = detector.ingest_probe(snapshot, existing.page_url)
    assert [task.id for task in touched] == [existing.id]
    stored = store.get_task(existing.id)
    assert stored is not None
    assert stored.extra["drm"] is True
    assert stored.status is TaskStatus.READY

    # A task discovered later on the same page inherits the DRM flag.
    later = detector.handle(observation("https://cdn.example.com/v/b.mp4", MediaKind.MP4))
    assert later is not None
    assert later.extra["drm"] is True
    assert later.extra["drm_signals"] == ["com.widevine.alpha"]


def test_probe_ignores_empty_page_url(store, settings) -> None:
    detector = MediaDetector(store, settings, fetcher=FakeFetcher())
    snapshot = _from_payload({"drm": {"supported": ["com.widevine.alpha"]}})
    assert snapshot is not None
    assert detector.ingest_probe(snapshot, "") == []


def test_prepare_headers_and_cookie_parsing() -> None:
    prepared = _prepare_headers(
        {
            "Referer": "https://site/",
            "Range": "bytes=0-1000",
            "Host": "cdn.example.com",
            "Cookie": "a=1; b=2",
        },
        user_agent="UA/2.0",
    )
    assert prepared["referer"] == "https://site/"
    assert prepared["cookie"] == "a=1; b=2"
    assert prepared["user-agent"] == "UA/2.0"
    assert "range" not in prepared and "host" not in prepared
    assert _parse_cookie_header("a=1; b=2; broken") == {"a": "1", "b": "2", "broken": ""}


@pytest.mark.parametrize("kind", [MediaKind.MP4, MediaKind.FLV, MediaKind.AUDIO, MediaKind.WEBM])
def test_direct_files_need_no_manifest_fetch(store, settings, kind: MediaKind) -> None:
    fetcher = FakeFetcher()
    detector = MediaDetector(store, settings, fetcher=fetcher)
    task = detector.handle(observation("https://cdn.example.com/v/file.bin", kind))

    assert task is not None
    assert task.status is TaskStatus.READY
    assert fetcher.requests == []


def test_mse_blob_on_a_new_page_does_not_annotate_another_pages_manifest(store, settings) -> None:
    """A manifest task belongs to its own page; MSE detection must respect that."""
    detector = MediaDetector(store, settings, fetcher=hls_fetcher())
    manifest = detector.handle(
        observation(
            "https://cdn.example.com/v/master.m3u8",
            MediaKind.HLS,
            page="https://site.example/watch/a",
        )
    )
    assert manifest is not None

    snapshot = _from_payload(
        {
            "sources": {"ms1": {"mimeTypes": ["video/mp4"], "sourceBuffers": 1}},
            "blobs": {"blob:https://site.example/other": {"mseId": "ms1"}},
            "append": {"total": 100, "count": 1},
        }
    )
    assert snapshot is not None

    touched = detector.ingest_probe(snapshot, "https://site.example/watch/b")
    assert len(touched) == 1
    placeholder = touched[0]
    assert placeholder.id != manifest.id
    assert placeholder.page_url == "https://site.example/watch/b"
    stored = store.get_task(manifest.id)
    assert stored is not None and "mse_blob" not in stored.extra
