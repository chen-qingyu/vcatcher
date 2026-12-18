"""Offline media recognition: URL classification and HLS/DASH manifest parsing."""

import pytest

from vcatcher.media.classify import (
    classify_url,
    looks_like_segment,
    normalize_mime,
)
from vcatcher.media.dash import (
    ManifestError,
    parse_duration,
    parse_manifest,
    select_representation,
)
from vcatcher.media.hls import (
    PlaylistError,
    parse_playlist,
    select_audio_rendition,
    select_variant,
)
from vcatcher.media.wrapped import unwrap_png
from vcatcher.models import MediaKind

# --------------------------------------------------------------------------
# classification
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("url", "mime", "expected"),
    [
        ("https://cdn.example.com/v/master.m3u8", None, MediaKind.HLS),
        ("https://cdn.example.com/v/master.M3U8?token=1", None, MediaKind.HLS),
        ("https://cdn.example.com/v/manifest.mpd", None, MediaKind.DASH),
        ("https://cdn.example.com/v/movie.mp4?auth=abc", None, MediaKind.MP4),
        ("https://cdn.example.com/v/clip.webm", None, MediaKind.WEBM),
        ("https://cdn.example.com/v/live.flv", None, MediaKind.FLV),
        ("https://cdn.example.com/v/seg-00001.ts", None, MediaKind.TS),
        ("https://cdn.example.com/v/audio.m4a", None, MediaKind.AUDIO),
        ("https://cdn.example.com/stream", "video/mp4; codecs=avc1", MediaKind.MP4),
        ("https://cdn.example.com/stream", "application/x-mpegURL; charset=utf-8", MediaKind.HLS),
        ("https://cdn.example.com/stream", "application/octet-stream", None),
        ("https://cdn.example.com/v/index.m3u8", "application/octet-stream", MediaKind.HLS),
        ("https://rou.video/api/hls/abc123", "image/png", MediaKind.HLS),
        ("https://rou.video/api/hls/abc123?kind=thumbs", "text/plain", None),
        ("https://rou.video/api/hls/abc123?kind=THUMBS", "text/plain", None),
        ("https://rou.video/api/hls/abc123?kind=video&kind=thumbs", "image/png", None),
        ("https://rou.video/api/hls/abc123?x=kind=thumbs", "image/png", MediaKind.HLS),
        ("https://rou.video/api/hls/seg1.png", "image/png", None),
        ("https://other.example/api/hls/seg1.ts", "video/mp2t", MediaKind.TS),
        ("https://rou.video/api/hls/abc123/seg1", "image/png", None),
        ("blob:https://example.com/6f0d2b1a", None, MediaKind.BLOB),
        ("https://example.com/watch?v=1&file=clip.m3u8", None, None),
        ("https://cdn.example.com/stream", "video/x-unknown-format", MediaKind.OTHER),
    ],
)
def test_classify_url(url: str, mime: str | None, expected: MediaKind | None) -> None:
    assert classify_url(url, mime) is expected


def test_segment_urls_are_told_apart_from_playlists() -> None:
    assert normalize_mime(" Video/MP4; codecs=x ") == "video/mp4"
    assert looks_like_segment("https://cdn/a/0001.ts")
    assert looks_like_segment("https://cdn/a/chunk-3.m4s")
    assert not looks_like_segment("https://cdn/a/index.m3u8")


def test_hls_fmp4_chunks_served_as_mp4_are_segments() -> None:
    assert looks_like_segment("https://cdn/a/259766185_240p_h264_849_ab.mp4")
    assert looks_like_segment("https://cdn/a/259766185_240p_h264_init_ab.mp4")
    assert looks_like_segment("https://cdn/a/chunk-7.mp4")
    # A whole video and an ad creative must keep becoming tasks.
    assert not looks_like_segment("https://cdn/a/movie.mp4")
    assert not looks_like_segment("https://cdn/a/9971-0-300x250.medium.mp4")


def test_png_rodu_chunk_carries_plain_and_compressed_payloads() -> None:
    import struct
    import zlib

    payload = b"\x47" + bytes(range(187)) * 3

    def wrapped(data: bytes, *, compressed: bool) -> bytes:
        flags = 1 if compressed else 0
        body = zlib.compress(data) if compressed else data
        chunk = b"roUd" + bytes([flags]) + body
        return b"\x89PNG\r\n\x1a\n" + struct.pack(">I", len(body) + 1) + chunk + b"\x00\x00\x00\x00"

    assert unwrap_png(wrapped(payload, compressed=False)) == payload
    assert unwrap_png(wrapped(payload, compressed=True)) == payload
    assert unwrap_png(b"\x89PNG\r\n\x1a\nnot really a png") is None
    assert unwrap_png(b"not a png") is None


# --------------------------------------------------------------------------
# HLS
# --------------------------------------------------------------------------

MASTER = """#EXTM3U
#EXT-X-VERSION:3
#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="aud",NAME="English",DEFAULT=YES,LANGUAGE="en",URI="audio/en.m3u8"
#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="aud",NAME="Chinese",URI="audio/zh.m3u8"
#EXT-X-STREAM-INF:BANDWIDTH=800000,AVERAGE-BANDWIDTH=700000,RESOLUTION=640x360,CODECS="avc1.4d401e,mp4a.40.2",AUDIO="aud"
low/index.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=2500000,RESOLUTION=1280x720,FRAME-RATE=29.97,AUDIO="aud"
high/index.m3u8
"""

HLS_MEDIA = """#EXTM3U
#EXT-X-VERSION:7
#EXT-X-TARGETDURATION:6
#EXT-X-MEDIA-SEQUENCE:100
#EXT-X-MAP:URI="init.mp4",BYTERANGE="720@0"
#EXT-X-KEY:METHOD=AES-128,URI="key.bin",IV=0x0102030405060708090a0b0c0d0e0f10
#EXTINF:6.006,first segment
#EXT-X-BYTERANGE:1800736@0
seg1.m4s
#EXTINF:6.006,
#EXT-X-BYTERANGE:1800736
seg1.m4s
#EXTINF:3.0,
seg2.m4s
#EXT-X-KEY:METHOD=NONE
#EXTINF:6.0,
seg3.m4s
#EXT-X-DISCONTINUITY
#EXTINF:6.0,
seg4.m4s
#EXT-X-ENDLIST
"""


def test_master_playlist_variants_and_renditions() -> None:
    playlist = parse_playlist(MASTER, "https://cdn.example.com/videos/master.m3u8")

    assert playlist.is_master
    assert playlist.segment_count == 0
    assert [v.uri for v in playlist.variants] == [
        "https://cdn.example.com/videos/low/index.m3u8",
        "https://cdn.example.com/videos/high/index.m3u8",
    ]
    high = playlist.variants[1]
    assert high.bandwidth == 2_500_000
    assert high.resolution == (1280, 720)
    assert high.frame_rate == 29.97

    assert select_variant(playlist).uri == high.uri
    assert select_variant(playlist, preference="lowest").bandwidth == 800_000
    assert select_variant(playlist, bandwidth=1_000_000).bandwidth == 800_000

    audio = select_audio_rendition(playlist, group_id="aud")
    assert audio is not None
    assert audio.uri == "https://cdn.example.com/videos/audio/en.m3u8"
    assert audio.is_default and audio.language == "en"


def test_media_playlist_segments_ranges_and_keys() -> None:
    playlist = parse_playlist(HLS_MEDIA, "https://cdn.example.com/videos/movie/index.m3u8")

    assert not playlist.is_master
    assert playlist.target_duration == 6.0
    assert playlist.media_sequence == 100
    assert playlist.end_list is True
    assert playlist.init_segment is not None
    assert playlist.init_segment.url == "https://cdn.example.com/videos/movie/init.mp4"
    assert playlist.init_segment.byte_range == (0, 719)

    assert playlist.segment_count == 5
    first, second, third, fourth, fifth = playlist.segments

    assert first.url == "https://cdn.example.com/videos/movie/seg1.m4s"
    assert first.duration == pytest.approx(6.006)
    assert first.byte_range == (0, 1_800_735)
    assert first.extra["title"] == "first segment"
    assert first.extra["encryption"] == "AES-128"
    assert first.key_uri == "https://cdn.example.com/videos/movie/key.bin"
    assert first.iv == "0x0102030405060708090a0b0c0d0e0f10"

    # Offset omitted -> continues right after the previous range.
    assert second.url == first.url
    assert second.byte_range == (1_800_736, 3_601_471)

    assert third.url.endswith("seg2.m4s")
    assert third.byte_range is None
    assert third.key_uri is not None

    assert fourth.key_uri is None and "encryption" not in fourth.extra
    assert fifth.extra.get("discontinuity") is True

    assert playlist.total_duration == pytest.approx(27.012)
    assert playlist.has_drm is False


def test_sample_aes_is_flagged_as_drm() -> None:
    text = """#EXTM3U
#EXT-X-KEY:METHOD=SAMPLE-AES,URI="skd://key-id",KEYFORMAT="com.apple.streamingkeydelivery"
#EXTINF:4,
seg1.ts
"""
    playlist = parse_playlist(text, "https://cdn.example.com/s.m3u8")
    assert playlist.has_drm is True
    assert playlist.segments[0].extra["drm"] is True


def test_empty_media_playlist_warns_but_parses() -> None:
    playlist = parse_playlist("#EXTM3U\n#EXT-X-TARGETDURATION:4\n", "https://cdn/e.m3u8")
    assert playlist.segment_count == 0
    assert playlist.warnings


@pytest.mark.parametrize("text", ["", "not a playlist", "<html></html>"])
def test_invalid_playlist_raises(text: str) -> None:
    with pytest.raises(PlaylistError):
        parse_playlist(text, "https://cdn/x.m3u8")


def test_select_variant_without_variants_raises() -> None:
    playlist = parse_playlist(HLS_MEDIA, "https://cdn.example.com/v/index.m3u8")
    with pytest.raises(PlaylistError):
        select_variant(playlist)


# --------------------------------------------------------------------------
# DASH
# --------------------------------------------------------------------------

NUMBERED = """<?xml version="1.0" encoding="utf-8"?>
<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="static"
     mediaPresentationDuration="PT2M" minBufferTime="PT1.5S"
     profiles="urn:mpeg:dash:profile:isoff-on-demand:2011">
  <BaseURL>https://cdn.example.com/content/</BaseURL>
  <Period id="p0">
    <AdaptationSet contentType="video" mimeType="video/mp4" segmentAlignment="true">
      <SegmentTemplate timescale="1000" duration="4000" startNumber="1"
                       initialization="$RepresentationID$/init.mp4"
                       media="$RepresentationID$/seg-$Number%03d$.m4s"/>
      <Representation id="720p" bandwidth="2000000" width="1280" height="720" codecs="avc1.4d401f"/>
      <Representation id="1080p" bandwidth="4000000" width="1920" height="1080" codecs="avc1.640028"/>
    </AdaptationSet>
    <AdaptationSet contentType="audio" mimeType="audio/mp4">
      <Representation id="audio-en" bandwidth="128000">
        <BaseURL>audio/en/</BaseURL>
        <SegmentTemplate timescale="1000" duration="4000" startNumber="1"
                         initialization="init.mp4" media="seg-$Number$.m4s"/>
      </Representation>
    </AdaptationSet>
  </Period>
</MPD>
"""

TIMELINE = """<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" mediaPresentationDuration="PT30S">
  <Period>
    <AdaptationSet contentType="video" mimeType="video/mp4">
      <Representation id="v1" bandwidth="1000" width="1920" height="1080">
        <SegmentTemplate timescale="90000" media="v1-$Time$.mp4" initialization="v1-init.mp4">
          <SegmentTimeline>
            <S t="0" d="180000" r="2"/>
            <S d="90000"/>
          </SegmentTimeline>
        </SegmentTemplate>
      </Representation>
    </AdaptationSet>
  </Period>
</MPD>"""

SEGMENT_LIST = """<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" mediaPresentationDuration="PT4S">
  <Period>
    <AdaptationSet contentType="audio" mimeType="audio/mp4">
      <Representation id="a1" bandwidth="128000">
        <BaseURL>audio/</BaseURL>
        <SegmentList timescale="1000" duration="2000">
          <Initialization sourceURL="a-init.mp4"/>
          <SegmentURL media="a-1.m4s"/>
          <SegmentURL media="a-2.m4s"/>
        </SegmentList>
      </Representation>
    </AdaptationSet>
  </Period>
</MPD>"""

SEGMENT_BASE = """<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" mediaPresentationDuration="PT10S">
  <Period>
    <AdaptationSet contentType="video" mimeType="video/mp4">
      <Representation id="single" bandwidth="500000">
        <BaseURL>movie.mp4</BaseURL>
        <SegmentBase indexRange="0-999">
          <Initialization range="0-499"/>
        </SegmentBase>
      </Representation>
    </AdaptationSet>
  </Period>
</MPD>"""

DRM_MPD = """<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" xmlns:cenc="urn:mpeg:cenc:2013"
     mediaPresentationDuration="PT8S">
  <Period>
    <AdaptationSet contentType="video" mimeType="video/mp4">
      <ContentProtection schemeIdUri="urn:uuid:edef8ba9-79d6-4ace-a3c8-27dcd51d21ed"
                         cenc:default_KID="12345678-1234-1234-1234-123456789012"/>
      <Representation id="drm" bandwidth="3000000">
        <SegmentTemplate timescale="1" duration="4" initialization="init.mp4" media="chunk-$Number$.m4s"/>
      </Representation>
    </AdaptationSet>
  </Period>
</MPD>"""


def test_numbered_segment_template() -> None:
    manifest = parse_manifest(NUMBERED, "https://cdn.example.com/content/stream.mpd")

    assert manifest.duration == 120.0
    assert manifest.is_live is False
    assert manifest.has_drm is False
    assert {r.id for r in manifest.video_representations} == {"720p", "1080p"}
    assert [r.id for r in manifest.audio_representations] == ["audio-en"]

    best = select_representation(manifest)
    assert best.id == "1080p" and best.kind == "video"
    assert len(best.segments) == 30
    assert best.total_duration == 120.0
    assert best.init_url == "https://cdn.example.com/content/1080p/init.mp4"
    assert best.segments[0].url == "https://cdn.example.com/content/1080p/seg-001.m4s"
    assert best.segments[-1].url == "https://cdn.example.com/content/1080p/seg-030.m4s"
    assert best.segments[0].duration == 4.0

    assert select_representation(manifest, bandwidth=2_500_000).id == "720p"

    audio = manifest.audio_representations[0]
    assert audio.segments[0].url == "https://cdn.example.com/content/audio/en/seg-1.m4s"
    assert audio.init_url == "https://cdn.example.com/content/audio/en/init.mp4"


def test_segment_timeline_with_time_template() -> None:
    manifest = parse_manifest(TIMELINE, "https://cdn.example.com/v/stream.mpd")
    rep = manifest.representations[0]

    assert len(rep.segments) == 4
    assert [s.url.rsplit("/", 1)[-1] for s in rep.segments] == [
        "v1-0.mp4",
        "v1-180000.mp4",
        "v1-360000.mp4",
        "v1-540000.mp4",
    ]
    assert [s.duration for s in rep.segments] == [2.0, 2.0, 2.0, 1.0]
    assert rep.init_url == "https://cdn.example.com/v/v1-init.mp4"


def test_segment_timeline_negative_repeat_covers_period_end() -> None:
    manifest = parse_manifest(
        """<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" mediaPresentationDuration="PT10S">
        <Period><AdaptationSet contentType="video"><Representation id="v" bandwidth="1">
        <SegmentTemplate timescale="1" media="s-$Time$.m4s">
        <SegmentTimeline><S t="0" d="3" r="-1"/></SegmentTimeline>
        </SegmentTemplate></Representation></AdaptationSet></Period></MPD>""",
        "https://cdn.example.com/v/stream.mpd",
    )

    starts = [segment.url.rsplit("-", 1)[-1] for segment in manifest.representations[0].segments]
    assert starts == ["0.m4s", "3.m4s", "6.m4s", "9.m4s"]


def test_segment_list() -> None:
    manifest = parse_manifest(SEGMENT_LIST, "https://cdn.example.com/v/stream.mpd")
    rep = manifest.representations[0]

    assert len(rep.segments) == 2
    assert rep.segments[0].duration == 2.0
    assert rep.segments[0].url == "https://cdn.example.com/v/audio/a-1.m4s"
    assert rep.init_url == "https://cdn.example.com/v/audio/a-init.mp4"


def test_segment_base_single_file() -> None:
    manifest = parse_manifest(SEGMENT_BASE, "https://cdn.example.com/v/stream.mpd")
    rep = manifest.representations[0]

    assert len(rep.segments) == 1
    assert rep.segments[0].url == "https://cdn.example.com/v/movie.mp4"
    assert rep.segments[0].extra["segment_base"] is True
    assert rep.segments[0].extra["index_range"] == (0, 999)


def test_drm_content_protection_is_flagged() -> None:
    manifest = parse_manifest(DRM_MPD, "https://cdn.example.com/v/stream.mpd")
    assert manifest.has_drm is True
    assert len(manifest.representations[0].segments) == 2


def test_mpd_without_period_warns() -> None:
    manifest = parse_manifest('<MPD xmlns="urn:mpeg:dash:schema:mpd:2011"/>', "https://h/m.mpd")
    assert manifest.representations == []
    assert manifest.warnings


def test_invalid_mpd_raises() -> None:
    for text in ("<html></html>", "not xml"):
        with pytest.raises(ManifestError):
            parse_manifest(text, "https://h/m.mpd")


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("PT1H2M3.5S", 3723.5), ("PT0S", 0.0), ("", None), ("nope", None)],
)
def test_parse_duration(raw: str, expected: float | None) -> None:
    assert parse_duration(raw) == expected
