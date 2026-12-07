"""HLS (``.m3u8``) playlist parsing.

Supports master playlists (variants, alternate renditions) and media playlists
(``EXTINF``, byte ranges, keys, init maps, discontinuities). Only local, pure
string parsing: fetching is the downloader's job.
"""

import contextlib
import re
from dataclasses import dataclass, field
from urllib.parse import urljoin

from ..models import Segment

_ATTR_RE = re.compile(r'([A-Za-z0-9_-]+)=("[^"]*"|[^,]*)')
_ENCRYPTED_METHODS = {"AES-128", "SAMPLE-AES", "SAMPLE-AES-CTR", "SAMPLE-AES-CENC"}


class PlaylistError(ValueError):
    """Raised when a playlist is not valid HLS or cannot be understood."""


def parse_attributes(payload: str) -> dict[str, str]:
    """Parse ``KEY=value,KEY="quoted,value"`` attribute lists."""
    attributes: dict[str, str] = {}
    for key, raw in _ATTR_RE.findall(payload):
        value = raw.strip()
        if len(value) >= 2 and value.startswith('"') and value.endswith('"'):
            value = value[1:-1]
        attributes[key.upper()] = value
    return attributes


@dataclass(slots=True)
class Variant:
    uri: str
    bandwidth: int | None = None
    average_bandwidth: int | None = None
    resolution: tuple[int, int] | None = None
    codecs: str = ""
    frame_rate: float | None = None
    audio_group: str = ""

    @property
    def label(self) -> str:
        parts = [self.uri.rsplit("/", 1)[-1]]
        if self.resolution:
            parts.append(f"{self.resolution[0]}x{self.resolution[1]}")
        if self.bandwidth:
            parts.append(f"{self.bandwidth // 1000} kbps")
        return " · ".join(parts)


@dataclass(slots=True)
class Rendition:
    type: str
    group_id: str = ""
    name: str = ""
    uri: str | None = None
    language: str = ""
    is_default: bool = False
    channels: str = ""


@dataclass(slots=True)
class KeyInfo:
    method: str
    uri: str | None = None
    iv: str | None = None
    key_format: str = ""

    @property
    def is_drm(self) -> bool:
        # AES-128 with a fetchable key is plain decryption; SAMPLE-AES family
        # usually means a DRM system we cannot legally or technically handle.
        if self.method == "AES-128" and not self.key_format:
            return False
        return self.method in {"SAMPLE-AES", "SAMPLE-AES-CTR", "SAMPLE-AES-CENC"} or bool(
            self.key_format and "identity" not in self.key_format
        )


@dataclass
class HlsPlaylist:
    base_url: str
    variants: list[Variant] = field(default_factory=list)
    renditions: list[Rendition] = field(default_factory=list)
    segments: list[Segment] = field(default_factory=list)
    init_segment: Segment | None = None
    target_duration: float | None = None
    media_sequence: int = 0
    end_list: bool = False
    version: int | None = None
    warnings: list[str] = field(default_factory=list)

    @property
    def is_master(self) -> bool:
        return bool(self.variants)

    @property
    def segment_count(self) -> int:
        return len(self.segments)

    @property
    def total_duration(self) -> float | None:
        if not self.segments:
            return None
        total = sum(s.duration for s in self.segments if s.duration)
        return round(total, 3) if total else None

    @property
    def has_drm(self) -> bool:
        return any(
            seg.extra.get("encryption") in {"SAMPLE-AES", "SAMPLE-AES-CTR", "SAMPLE-AES-CENC"}
            or seg.extra.get("drm")
            for seg in self.segments
        )


def parse_playlist(text: str, base_url: str) -> HlsPlaylist:
    """Parse an HLS playlist whose relative URIs resolve against ``base_url``."""
    if text.startswith("\ufeff"):
        text = text[1:]
    lines = text.splitlines()
    if not any(line.strip().upper().startswith("#EXTM3U") for line in lines[:3]):
        raise PlaylistError("不是 HLS 播放列表（缺少 #EXTM3U 头）")

    playlist = HlsPlaylist(base_url=base_url)

    pending_variant: dict[str, str] | None = None
    pending_duration: float | None = None
    pending_title = ""
    pending_range: tuple[int, int | None] | None = None
    current_key: KeyInfo | None = None
    discontinuity = False
    # Byte-range bookkeeping: RFC 8216 allows omitting the offset.
    last_range_url = ""
    last_range_end = -1

    for raw_line in lines:
        line = raw_line.strip()
        if not line:
            continue

        if line.startswith("#EXT"):
            payload = line.split(":", 1)[1] if ":" in line else ""
            tag = line.split(":", 1)[0].upper()

            if tag == "#EXT-X-STREAM-INF":
                pending_variant = parse_attributes(payload)
            elif tag == "#EXT-X-MEDIA":
                playlist.renditions.append(_parse_rendition(parse_attributes(payload), base_url))
            elif tag == "#EXTINF":
                duration_text, _, title = payload.partition(",")
                try:
                    pending_duration = float(duration_text.strip())
                except ValueError as exc:
                    raise PlaylistError(f"非法的 EXTINF：{line}") from exc
                pending_title = title.strip()
            elif tag == "#EXT-X-BYTERANGE":
                length_text, _, offset_text = payload.partition("@")
                try:
                    length = int(length_text.strip())
                    offset = int(offset_text.strip()) if offset_text.strip() else None
                except ValueError as exc:
                    raise PlaylistError(f"非法的 BYTERANGE：{line}") from exc
                pending_range = (length, offset)
            elif tag == "#EXT-X-KEY":
                attrs = parse_attributes(payload)
                method = attrs.get("METHOD", "NONE").upper()
                if method == "NONE":
                    current_key = None
                else:
                    current_key = KeyInfo(
                        method=method,
                        uri=urljoin(base_url, attrs["URI"]) if attrs.get("URI") else None,
                        iv=attrs.get("IV"),
                        key_format=attrs.get("KEYFORMAT", ""),
                    )
            elif tag in {"#EXT-X-SESSION-KEY"}:
                attrs = parse_attributes(payload)
                method = attrs.get("METHOD", "").upper()
                if method in _ENCRYPTED_METHODS and method != "AES-128":
                    playlist.warnings.append(f"会话密钥使用 {method}，可能受 DRM 保护")
            elif tag == "#EXT-X-MAP":
                attrs = parse_attributes(payload)
                uri = attrs.get("URI")
                if not uri:
                    raise PlaylistError("EXT-X-MAP 缺少 URI")
                playlist.init_segment = Segment(
                    idx=-1,
                    url=urljoin(base_url, uri),
                    byte_range=_parse_range_attr(attrs.get("BYTERANGE")),
                )
            elif tag == "#EXT-X-TARGETDURATION":
                with contextlib.suppress(ValueError):
                    playlist.target_duration = float(payload.strip())
            elif tag == "#EXT-X-MEDIA-SEQUENCE":
                with contextlib.suppress(ValueError):
                    playlist.media_sequence = int(payload.strip())
            elif tag == "#EXT-X-DISCONTINUITY":
                discontinuity = True
            elif tag == "#EXT-X-ENDLIST":
                playlist.end_list = True
            elif tag == "#EXT-X-VERSION":
                with contextlib.suppress(ValueError):
                    playlist.version = int(payload.strip())
            continue

        if line.startswith("#"):
            continue

        uri = urljoin(base_url, line)

        if pending_variant is not None:
            playlist.variants.append(_parse_variant(pending_variant, uri))
            pending_variant = None
            continue

        byte_range: tuple[int, int] | None = None
        if pending_range is not None:
            length, offset = pending_range
            if offset is None:
                offset = last_range_end if last_range_url == uri else 0
            byte_range = (offset, offset + length - 1)
            last_range_url = uri
            last_range_end = offset + length

        extra: dict[str, object] = {}
        if pending_title:
            extra["title"] = pending_title
        if discontinuity:
            extra["discontinuity"] = True
            discontinuity = False
        if current_key is not None:
            extra["encryption"] = current_key.method
            if current_key.uri:
                extra["key_uri"] = current_key.uri
            if current_key.iv:
                extra["iv"] = current_key.iv
            if current_key.is_drm:
                extra["drm"] = True

        playlist.segments.append(
            Segment(
                idx=len(playlist.segments),
                url=uri,
                duration=pending_duration,
                byte_range=byte_range,
                key_uri=current_key.uri if current_key else None,
                iv=current_key.iv if current_key else None,
                extra=extra,
            )
        )
        pending_duration = None
        pending_title = ""
        pending_range = None

    if not playlist.segments:
        playlist.warnings.append("播放列表中没有媒体分片（可能是空列表或直播窗口未开始）")
    return playlist


def select_variant(
    playlist: HlsPlaylist,
    preference: str = "highest",
    bandwidth: int | None = None,
) -> Variant:
    """Pick a variant: highest by default, optionally capped to a bandwidth."""
    if not playlist.variants:
        raise PlaylistError("播放列表不包含码率变体")
    candidates = playlist.variants
    if bandwidth is not None:
        affordable = [v for v in candidates if (v.bandwidth or 0) <= bandwidth]
        candidates = affordable or candidates
        return max(candidates, key=lambda v: v.bandwidth or 0)
    if preference == "lowest":
        return min(candidates, key=lambda v: v.bandwidth or 0)
    return max(candidates, key=lambda v: v.bandwidth or 0)


def select_audio_rendition(playlist: HlsPlaylist, group_id: str | None = None) -> Rendition | None:
    """Default (or first) audio rendition with a URI, if the master declares one."""
    audios = [
        r
        for r in playlist.renditions
        if r.type.upper() == "AUDIO" and r.uri and (group_id is None or r.group_id == group_id)
    ]
    if not audios:
        return None
    defaults = [r for r in audios if r.is_default]
    return (defaults or audios)[0]


def _parse_variant(attrs: dict[str, str], uri: str) -> Variant:
    resolution: tuple[int, int] | None = None
    if "RESOLUTION" in attrs:
        match = re.fullmatch(r"(\d+)[xX](\d+)", attrs["RESOLUTION"].strip())
        if match:
            resolution = (int(match.group(1)), int(match.group(2)))
    return Variant(
        uri=uri,
        bandwidth=_int_or_none(attrs.get("BANDWIDTH")),
        average_bandwidth=_int_or_none(attrs.get("AVERAGE-BANDWIDTH")),
        resolution=resolution,
        codecs=attrs.get("CODECS", ""),
        frame_rate=_float_or_none(attrs.get("FRAME-RATE")),
        audio_group=attrs.get("AUDIO", ""),
    )


def _parse_rendition(attrs: dict[str, str], base_url: str) -> Rendition:
    uri = attrs.get("URI")
    return Rendition(
        type=attrs.get("TYPE", "").upper(),
        group_id=attrs.get("GROUP-ID", ""),
        name=attrs.get("NAME", ""),
        uri=urljoin(base_url, uri) if uri else None,
        language=attrs.get("LANGUAGE", ""),
        is_default=attrs.get("DEFAULT", "").upper() == "YES",
        channels=attrs.get("CHANNELS", ""),
    )


def _parse_range_attr(raw: str | None) -> tuple[int, int] | None:
    """``BYTERANGE="<length>[@<offset>]"`` on ``EXT-X-MAP``."""
    if not raw:
        return None
    length_text, _, offset_text = raw.partition("@")
    try:
        length = int(length_text)
        offset = int(offset_text) if offset_text else 0
    except ValueError:
        return None
    if length <= 0:
        return None
    return (offset, offset + length - 1)


def _int_or_none(raw: str | None) -> int | None:
    try:
        return int(raw) if raw is not None else None
    except ValueError:
        return None


def _float_or_none(raw: str | None) -> float | None:
    try:
        return float(raw) if raw is not None else None
    except ValueError:
        return None
