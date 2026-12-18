"""HLS alternate audio renditions and per-segment EXT-X-MAP bindings."""

import shutil

import pytest
from support import Assets, MediaServer

from vcatcher.capture.cdp import MediaObservation
from vcatcher.capture.detector import MediaDetector
from vcatcher.download.auto import AutoDownloader
from vcatcher.download.ffmpeg import probe
from vcatcher.download.pipeline import TaskPipeline
from vcatcher.media.hls import parse_playlist
from vcatcher.models import MediaKind, MediaTask, Segment, TaskStatus

FFMPEG = shutil.which("ffmpeg") or ""

MASTER_WITH_AUDIO = """#EXTM3U
#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="aud",NAME="English",DEFAULT=YES,LANGUAGE="en",CHANNELS="2",URI="audio/en.m3u8"
#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="other",NAME="Other",DEFAULT=YES,URI="audio/other.m3u8"
#EXT-X-STREAM-INF:BANDWIDTH=2000000,RESOLUTION=1280x720,AUDIO="aud"
high/index.m3u8
"""

VIDEO_MEDIA = """#EXTM3U
#EXT-X-TARGETDURATION:4
#EXTINF:4.0,
video0.ts
#EXT-X-ENDLIST
"""

AUDIO_MEDIA = """#EXTM3U
#EXT-X-VERSION:7
#EXT-X-TARGETDURATION:4
#EXT-X-MEDIA-SEQUENCE:25
#EXT-X-MAP:URI="voices/init.mp4",BYTERANGE="720@0"
#EXT-X-KEY:METHOD=AES-128,URI="voices/voice.key",IV=0X0102030405060708090A0B0C0D0E0F10
#EXTINF:4.0,
#EXT-X-BYTERANGE:1800736@0
voice0.m4s
#EXTINF:4.0,
#EXT-X-BYTERANGE:1800736
voice0.m4s
#EXT-X-ENDLIST
"""

MULTI_MAP = """#EXTM3U
#EXT-X-VERSION:7
#EXT-X-TARGETDURATION:4
#EXT-X-MAP:URI="init-a.mp4"
#EXTINF:2.0,
a0.m4s
#EXTINF:2.0,
a1.m4s
#EXT-X-DISCONTINUITY
#EXT-X-MAP:URI="init-b.mp4",BYTERANGE="105@5"
#EXTINF:2.0,
b0.m4s
#EXT-X-MAP:URI="init-a.mp4"
#EXTINF:2.0,
a2.m4s
#EXT-X-ENDLIST
"""


class FakeFetcher:
    def __init__(self, responses: dict[str, str]) -> None:
        self.responses = responses
        self.requests: list[tuple[str, dict[str, str]]] = []

    def fetch(self, url: str, headers: dict[str, str]) -> str:
        self.requests.append((url, dict(headers)))
        return self.responses[url]


@pytest.fixture
def server():
    with MediaServer() as instance:
        yield instance


def test_each_segment_binds_to_its_own_map_and_survives_serialization() -> None:
    playlist = parse_playlist(MULTI_MAP, "https://cdn.example.com/v/index.m3u8")

    assert [item.url for item in playlist.init_segments] == [
        "https://cdn.example.com/v/init-a.mp4",
        "https://cdn.example.com/v/init-b.mp4",
    ]
    assert playlist.init_segments[1].byte_range == (5, 109)
    assert [(segment.init_url, segment.init_range) for segment in playlist.segments] == [
        ("https://cdn.example.com/v/init-a.mp4", None),
        ("https://cdn.example.com/v/init-a.mp4", None),
        ("https://cdn.example.com/v/init-b.mp4", (5, 109)),
        ("https://cdn.example.com/v/init-a.mp4", None),
    ]
    assert [segment.extra.get("discontinuity", False) for segment in playlist.segments] == [
        False,
        False,
        True,
        False,
    ]

    restored = Segment.from_dict(playlist.segments[2].to_dict())
    assert restored.init_url == "https://cdn.example.com/v/init-b.mp4"
    assert restored.init_range == (5, 109)
    assert "init_range" in restored.to_dict()

    groups = TaskPipeline._init_groups(playlist.segments, playlist.init_segment)
    assert [(init.url if init else None, [s.idx for s in group]) for init, group in groups] == [
        ("https://cdn.example.com/v/init-a.mp4", [0, 1]),
        ("https://cdn.example.com/v/init-b.mp4", [2]),
        ("https://cdn.example.com/v/init-a.mp4", [3]),
    ]


def test_master_rendition_is_enriched_with_full_audio_segment_metadata(store, settings) -> None:
    base = "https://cdn.example.com/v/ext/"
    fetcher = FakeFetcher(
        {
            base + "master.m3u8": MASTER_WITH_AUDIO,
            base + "high/index.m3u8": VIDEO_MEDIA,
            base + "audio/en.m3u8": AUDIO_MEDIA,
            base + "audio/other.m3u8": AUDIO_MEDIA,
        }
    )
    detector = MediaDetector(store, settings, fetcher=fetcher)
    task = detector.handle(
        MediaObservation(
            url=base + "master.m3u8",
            kind=MediaKind.HLS,
            page_url="https://site.example/watch/ext",
            headers={"referer": "https://site.example/watch/ext"},
        )
    )
    assert task is not None and task.status is TaskStatus.READY
    assert [url for url, _ in fetcher.requests] == [
        base + "master.m3u8",
        base + "high/index.m3u8",
        base + "audio/en.m3u8",
    ]
    audio = task.extra["audio"]
    assert audio["uri"] == base + "audio/en.m3u8"
    assert audio["language"] == "en" and audio["channels"] == "2"
    assert audio["duration"] == 8.0
    assert audio["media_sequence"] == 25 and audio["end_list"] is True
    assert audio["init_url"] == base + "audio/voices/init.mp4"
    assert audio["init_range"] == [0, 719]
    first, second = audio["segments"]
    assert first["url"] == base + "audio/voice0.m4s"
    assert first["byte_range"] == [0, 1_800_735]
    assert first["key_uri"] == base + "audio/voices/voice.key"
    assert first["iv"] == "0X0102030405060708090A0B0C0D0E0F10"
    assert first["extra"]["encryption"] == "AES-128"
    assert first["init_url"] == base + "audio/voices/init.mp4"
    assert first["init_range"] == [0, 719]
    assert second["byte_range"] == [1_800_736, 3_601_471]

    plan = TaskPipeline._audio_plan(task)
    assert plan is not None
    assert plan.decrypt is True
    assert plan.sequence_base == 25
    assert plan.init is not None and plan.init.byte_range == (0, 719)
    assert len(plan.segments) == 2
    assert plan.segments[0].init_range == (0, 719)
    assert plan.segments[1].key_uri == base + "audio/voices/voice.key"
    assert plan.segments[1].extra["encryption"] == "AES-128"


def test_external_audio_is_downloaded_decrypted_and_muxed(
    tmp_path, store, settings, media_assets: Assets
) -> None:
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    key = bytes(range(16))
    iv = bytes(range(16, 32))
    plain = media_assets.audio_only.read_bytes()
    padding = 16 - len(plain) % 16
    encryptor = Cipher(algorithms.AES(key), modes.CBC(iv)).encryptor()
    encrypted = encryptor.update(plain + bytes([padding]) * padding) + encryptor.finalize()

    with MediaServer() as media:
        for index, path in enumerate(media_assets.video_ts_segments):
            media.state.add(f"/hlsaudio/v{index}.ts", path.read_bytes())
        media.state.add("/hlsaudio/voice.enc", encrypted)
        media.state.add("/hlsaudio/voice.key", key)
        video_playlist = (
            "#EXTM3U\n#EXT-X-TARGETDURATION:2\n"
            + "".join(
                f"#EXTINF:1.0,\n{media.url(f'/hlsaudio/v{index}.ts')}\n"
                for index in range(len(media_assets.video_ts_segments))
            )
            + "#EXT-X-ENDLIST\n"
        )
        audio_playlist = (
            "#EXTM3U\n#EXT-X-TARGETDURATION:2\n#EXT-X-MEDIA-SEQUENCE:7\n"
            f'#EXT-X-KEY:METHOD=AES-128,URI="{media.url("/hlsaudio/voice.key")}",'
            f"IV=0x{iv.hex()}\n#EXTINF:2.0,\n{media.url('/hlsaudio/voice.enc')}\n#EXT-X-ENDLIST\n"
        )
        master = (
            "#EXTM3U\n"
            f'#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="aud",NAME="English",DEFAULT=YES,LANGUAGE="en",'
            f'URI="{media.url("/hlsaudio/audio.m3u8")}"\n'
            f'#EXT-X-STREAM-INF:BANDWIDTH=1000000,RESOLUTION=320x240,AUDIO="aud"\n'
            f"{media.url('/hlsaudio/video.m3u8')}\n"
        )
        fetcher = FakeFetcher(
            {
                media.url("/hlsaudio/master.m3u8"): master,
                media.url("/hlsaudio/video.m3u8"): video_playlist,
                media.url("/hlsaudio/audio.m3u8"): audio_playlist,
            }
        )
        detector = MediaDetector(store, settings, fetcher=fetcher)
        task = detector.handle(
            MediaObservation(
                url=media.url("/hlsaudio/master.m3u8"),
                kind=MediaKind.HLS,
                page_url="https://site.example/watch/hlsaudio",
                headers={"referer": "https://site.example/watch/hlsaudio"},
            )
        )
        assert task is not None and task.status is TaskStatus.READY
        assert task.extra["audio"]["segments"][0]["extra"]["encryption"] == "AES-128"
        outcome = TaskPipeline(store, settings).run(task, output_dir=tmp_path, keep_segments=True)
        assert outcome.output is not None and outcome.output.exists()
        info = probe(FFMPEG, outcome.output)
        assert info.has_video and info.has_audio
        assert info.duration == pytest.approx(2.0, abs=0.5)
        assert media.state.count("/hlsaudio/voice.key") == 1
        decrypted_audio = settings.work_dir / task.id / "audio" / "00000.enc"
        assert decrypted_audio.read_bytes() == plain


def test_leaf_variant_seen_before_master_is_absorbed_without_stale_auto_candidate(store, settings) -> None:
    base = "https://cdn.example.com/v/late/"
    master_url = base + "master.m3u8"
    leaf_url = base + "low/index.m3u8"
    master = "#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1000000,RESOLUTION=640x360\nlow/index.m3u8\n"
    long_media = "#EXTM3U\n#EXT-X-TARGETDURATION:120\n#EXTINF:120.0,\nvideo0.ts\n#EXT-X-ENDLIST\n"
    fetcher = FakeFetcher({leaf_url: long_media, master_url: master})
    auto = AutoDownloader(store, settings, settle=60.0)
    detector = MediaDetector(store, settings, fetcher=fetcher, on_new=auto.offer, on_update=auto.offer)
    page = "https://site.example/watch/late"
    leaf = detector.handle(MediaObservation(url=leaf_url, kind=MediaKind.HLS, page_url=page))
    assert leaf is not None and leaf.status is TaskStatus.READY
    assert set(auto._candidates[page]) == {leaf.id}

    master_task = detector.handle(MediaObservation(url=master_url, kind=MediaKind.HLS, page_url=page))
    assert master_task is not None and master_task.status is TaskStatus.READY
    assert [task.id for task in store.list_tasks(kind="hls")] == [master_task.id]
    assert store.get_task(leaf.id) is None
    assert detector._variant_index[leaf_url] == master_task.id
    assert leaf.id in master_task.extra["absorbed_leaf_tasks"]
    # The previous leaf candidate was withdrawn; the master is the only one left.
    assert set(auto._candidates[page]) == {master_task.id}
    assert auto._deadlines[page] > 0


def test_pipeline_downloads_each_map_and_switches_init_between_groups(
    media_assets: Assets, store, settings
) -> None:
    parts = media_assets.fmp4_segments
    middle = max(1, len(parts) // 2)
    assert middle < len(parts)
    with MediaServer() as media:
        init_a = media.url("/maps/init-a.mp4")
        init_b = media.url("/maps/init-b.mp4")
        media.state.add("/maps/init-a.mp4", media_assets.fmp4_init.read_bytes())
        media.state.add("/maps/init-b.mp4", media_assets.fmp4_init.read_bytes())
        segments = []
        for index, path in enumerate(parts):
            media.state.add(f"/maps/seg{index}.m4s", path.read_bytes())
            segments.append(
                Segment(
                    idx=index,
                    url=media.url(f"/maps/seg{index}.m4s"),
                    duration=1.0,
                    init_url=init_a if index < middle else init_b,
                )
            )
        task = MediaTask.create(
            media.url("/maps/index.m3u8"),
            MediaKind.HLS,
            title="多 map 测试",
            segments=segments,
            # Older state only knew the last map. Per-segment bindings must win.
            extra={"init_url": init_b, "hls": {"end_list": True, "media_sequence": 0}},
        )
        store.upsert_task(task)
        outcome = TaskPipeline(store, settings).run(task)

        assert outcome.output is not None and outcome.output.exists()
        info = probe(FFMPEG, outcome.output)
        assert info.has_video
        assert info.duration == pytest.approx(2.0, abs=0.5)
        assert media.state.count("/maps/init-a.mp4") == 1
        assert media.state.count("/maps/init-b.mp4") == 1
        assert outcome.segments is not None
        assert outcome.segments.completed == len(parts)
        assert outcome.segments.failed == 0
