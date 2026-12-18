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
# A quoted attribute value is at least a pair of double quotes around its text.
_MIN_QUOTED_LENGTH = 2


class PlaylistError(ValueError):
    """Raised when a playlist is not valid HLS or cannot be understood."""


def parse_attributes(payload: str) -> dict[str, str]:
    """Parse ``KEY=value,KEY="quoted,value"`` attribute lists."""
    attributes: dict[str, str] = {}
    for key, raw in _ATTR_RE.findall(payload):
        value = raw.strip()
        if len(value) >= _MIN_QUOTED_LENGTH and value.startswith('"') and value.endswith('"'):
            value = value[1:-1]
        attributes[key.upper()] = value
    return attributes


@dataclass(slots=True)
class Variant:
    """One ``EXT-X-STREAM-INF`` entry: a bitrate rung and its media URI."""

    uri: str
    bandwidth: int | None = None
    average_bandwidth: int | None = None
    resolution: tuple[int, int] | None = None
    codecs: str = ""
    frame_rate: float | None = None
    audio_group: str = ""

    @property
    def label(self) -> str:
        """Build a short label from the file name, resolution and bitrate."""
        parts = [self.uri.rsplit("/", 1)[-1]]
        if self.resolution:
            parts.append(f"{self.resolution[0]}x{self.resolution[1]}")
        if self.bandwidth:
            parts.append(f"{self.bandwidth // 1000} kbps")
        return " · ".join(parts)


@dataclass(slots=True)
class Rendition:
    """One ``EXT-X-MEDIA`` entry: an alternative audio or subtitle track."""

    type: str
    group_id: str = ""
    name: str = ""
    uri: str | None = None
    language: str = ""
    is_default: bool = False
    channels: str = ""


@dataclass(slots=True)
class KeyInfo:
    """The ``EXT-X-KEY`` encryption context applied to following segments."""

    method: str
    uri: str | None = None
    iv: str | None = None
    key_format: str = ""

    @property
    def is_drm(self) -> bool:
        """Return whether the declared encryption implies a DRM system we cannot use."""
        # AES-128 with a fetchable key is plain decryption; SAMPLE-AES family
        # usually means a DRM system we cannot legally or technically handle.
        if self.method == "AES-128" and not self.key_format:
            return False
        return self.method in {"SAMPLE-AES", "SAMPLE-AES-CTR", "SAMPLE-AES-CENC"} or bool(
            self.key_format and "identity" not in self.key_format
        )


@dataclass
class HlsPlaylist:
    """A parsed playlist: its variants, renditions and media segments."""

    base_url: str
    variants: list[Variant] = field(default_factory=list)
    renditions: list[Rendition] = field(default_factory=list)
    segments: list[Segment] = field(default_factory=list)
    #: Last map encountered (kept for single-init callers); use the per-segment
    #: bindings or ``init_segments`` for playlists with more than one map.
    init_segment: Segment | None = None
    #: Every distinct EXT-X-MAP in declaration order.
    init_segments: list[Segment] = field(default_factory=list)
    target_duration: float | None = None
    media_sequence: int = 0
    end_list: bool = False
    version: int | None = None
    warnings: list[str] = field(default_factory=list)

    @property
    def is_master(self) -> bool:
        """Return whether this is a master playlist, i.e. it declares variants."""
        return bool(self.variants)

    @property
    def segment_count(self) -> int:
        """Return the number of media segments in the playlist."""
        return len(self.segments)

    @property
    def total_duration(self) -> float | None:
        """Return the summed segment duration in seconds, if any is known."""
        if not self.segments:
            return None
        total = sum(s.duration for s in self.segments if s.duration)
        return round(total, 3) if total else None

    @property
    def has_drm(self) -> bool:
        """Return whether any segment carries DRM-protected encryption."""
        return any(
            seg.extra.get("encryption") in {"SAMPLE-AES", "SAMPLE-AES-CTR", "SAMPLE-AES-CENC"}
            or seg.extra.get("drm")
            for seg in self.segments
        )


@dataclass(slots=True)
class _PlaylistState:
    """Mutable cursor shared by the per-line playlist handlers."""

    playlist: HlsPlaylist
    base_url: str
    pending_variant: dict[str, str] | None = None
    pending_duration: float | None = None
    pending_title: str = ""
    pending_range: tuple[int, int | None] | None = None
    current_map: Segment | None = None
    current_key: KeyInfo | None = None
    discontinuity: bool = False
    # Byte-range bookkeeping: RFC 8216 allows omitting the offset.
    last_range_url: str = ""
    last_range_end: int = -1


def parse_playlist(text: str, base_url: str) -> HlsPlaylist:
    """Parse an HLS playlist whose relative URIs resolve against ``base_url``."""
    text = text.removeprefix("\ufeff")
    lines = text.splitlines()
    if not _declares_hls(lines):
        raise PlaylistError("不是 HLS 播放列表（缺少 #EXTM3U 头）")

    state = _PlaylistState(playlist=HlsPlaylist(base_url=base_url), base_url=base_url)
    for raw_line in lines:
        _consume_line(state, raw_line)

    if not state.playlist.segments:
        state.playlist.warnings.append("播放列表中没有媒体分片（可能是空列表或直播窗口未开始）")
    return state.playlist


def _declares_hls(lines: list[str]) -> bool:
    return any(line.strip().upper().startswith("#EXTM3U") for line in lines[:3])


def _consume_line(state: _PlaylistState, raw_line: str) -> None:
    line = raw_line.strip()
    if not line:
        return
    if line.startswith("#EXT"):
        payload = line.split(":", 1)[1] if ":" in line else ""
        tag = line.split(":", 1)[0].upper()
        _consume_tag(state, tag, payload, line)
        return
    if not line.startswith("#"):
        _consume_uri(state, line)


def _consume_tag(state: _PlaylistState, tag: str, payload: str, line: str) -> None:
    if _consume_segment_tag(state, tag, payload, line):
        return
    if _consume_encryption_tag(state, tag, payload):
        return
    _consume_metadata_tag(state, tag, payload)


def _consume_segment_tag(state: _PlaylistState, tag: str, payload: str, line: str) -> bool:
    if tag == "#EXT-X-STREAM-INF":
        state.pending_variant = parse_attributes(payload)
    elif tag == "#EXT-X-MEDIA":
        state.playlist.renditions.append(_parse_rendition(parse_attributes(payload), state.base_url))
    elif tag == "#EXTINF":
        _apply_extinf(state, payload, line)
    elif tag == "#EXT-X-BYTERANGE":
        _apply_byterange(state, payload, line)
    elif tag == "#EXT-X-KEY":
        state.current_key = _parse_key(parse_attributes(payload), state.base_url)
    else:
        return False
    return True


def _apply_extinf(state: _PlaylistState, payload: str, line: str) -> None:
    duration_text, _, title = payload.partition(",")
    try:
        state.pending_duration = float(duration_text.strip())
    except ValueError as exc:
        raise PlaylistError(f"非法的 EXTINF：{line}") from exc
    state.pending_title = title.strip()


def _apply_byterange(state: _PlaylistState, payload: str, line: str) -> None:
    length_text, _, offset_text = payload.partition("@")
    try:
        length = int(length_text.strip())
        offset = int(offset_text.strip()) if offset_text.strip() else None
    except ValueError as exc:
        raise PlaylistError(f"非法的 BYTERANGE：{line}") from exc
    state.pending_range = (length, offset)


def _parse_key(attrs: dict[str, str], base_url: str) -> KeyInfo | None:
    method = attrs.get("METHOD", "NONE").upper()
    if method == "NONE":
        return None
    return KeyInfo(
        method=method,
        uri=urljoin(base_url, attrs["URI"]) if attrs.get("URI") else None,
        iv=attrs.get("IV"),
        key_format=attrs.get("KEYFORMAT", ""),
    )


def _consume_encryption_tag(state: _PlaylistState, tag: str, payload: str) -> bool:
    if tag == "#EXT-X-SESSION-KEY":
        attrs = parse_attributes(payload)
        method = attrs.get("METHOD", "").upper()
        if method in _ENCRYPTED_METHODS and method != "AES-128":
            state.playlist.warnings.append(f"会话密钥使用 {method}，可能受 DRM 保护")
    elif tag == "#EXT-X-MAP":
        attrs = parse_attributes(payload)
        uri = attrs.get("URI")
        if not uri:
            raise PlaylistError("EXT-X-MAP 缺少 URI")
        init_map = Segment(
            idx=-1,
            url=urljoin(state.base_url, uri),
            byte_range=_parse_range_attr(attrs.get("BYTERANGE")),
        )
        state.playlist.init_segment = init_map
        state.current_map = init_map
        key = (init_map.url, init_map.byte_range)
        if not any((item.url, item.byte_range) == key for item in state.playlist.init_segments):
            state.playlist.init_segments.append(init_map)
    else:
        return False
    return True


def _consume_metadata_tag(state: _PlaylistState, tag: str, payload: str) -> None:
    if tag == "#EXT-X-TARGETDURATION":
        with contextlib.suppress(ValueError):
            state.playlist.target_duration = float(payload.strip())
    elif tag == "#EXT-X-MEDIA-SEQUENCE":
        with contextlib.suppress(ValueError):
            state.playlist.media_sequence = int(payload.strip())
    elif tag == "#EXT-X-DISCONTINUITY":
        state.discontinuity = True
    elif tag == "#EXT-X-ENDLIST":
        state.playlist.end_list = True
    elif tag == "#EXT-X-VERSION":
        with contextlib.suppress(ValueError):
            state.playlist.version = int(payload.strip())


def _consume_uri(state: _PlaylistState, raw_uri: str) -> None:
    uri = urljoin(state.base_url, raw_uri)

    if state.pending_variant is not None:
        state.playlist.variants.append(_parse_variant(state.pending_variant, uri))
        state.pending_variant = None
        return

    state.playlist.segments.append(
        Segment(
            idx=len(state.playlist.segments),
            url=uri,
            duration=state.pending_duration,
            byte_range=_byte_range_for(state, uri),
            key_uri=state.current_key.uri if state.current_key else None,
            iv=state.current_key.iv if state.current_key else None,
            extra=_segment_extra(state),
            init_url=state.current_map.url if state.current_map else None,
            init_range=state.current_map.byte_range if state.current_map else None,
        )
    )
    state.pending_duration = None
    state.pending_title = ""
    state.pending_range = None


def _byte_range_for(state: _PlaylistState, uri: str) -> tuple[int, int] | None:
    if state.pending_range is None:
        return None
    length, offset = state.pending_range
    if offset is None:
        offset = state.last_range_end if state.last_range_url == uri else 0
    state.last_range_url = uri
    state.last_range_end = offset + length
    return (offset, offset + length - 1)


def _segment_extra(state: _PlaylistState) -> dict[str, object]:
    extra: dict[str, object] = {}
    if state.pending_title:
        extra["title"] = state.pending_title
    if state.discontinuity:
        extra["discontinuity"] = True
        state.discontinuity = False
    if state.current_key is not None:
        extra["encryption"] = state.current_key.method
        if state.current_key.uri:
            extra["key_uri"] = state.current_key.uri
        if state.current_key.iv:
            extra["iv"] = state.current_key.iv
        if state.current_key.is_drm:
            extra["drm"] = True
    return extra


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
