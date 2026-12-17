"""DASH (``.mpd``) manifest parsing.

Handles the three ways DASH describes media segments:

* ``SegmentTemplate``  - ``$Number$`` / ``$Time$`` / ``$RepresentationID$`` /
  ``$Bandwidth$`` with optional ``SegmentTimeline``
* ``SegmentList``      - explicit ``SegmentURL@media`` entries
* ``SegmentBase``      - one file per representation (optionally index-ranged)

Also resolves ``BaseURL`` inheritance (MPD -> Period -> AdaptationSet ->
Representation), exposes audio/video representations and flags DRM protection.
"""

import math
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from urllib.parse import urljoin

from ..models import Segment

MAX_SEGMENTS = 20_000

_ISO_DURATION_RE = re.compile(
    r"^P(?:(?P<days>\d+(?:\.\d+)?)D)?"
    r"(?:T(?:(?P<hours>\d+(?:\.\d+)?)H)?"
    r"(?:(?P<minutes>\d+(?:\.\d+)?)M)?"
    r"(?:(?P<seconds>\d+(?:\.\d+)?)S)?)?$"
)
_TEMPLATE_TOKEN_RE = re.compile(r"\$(RepresentationID|Number|Bandwidth|Time)(?:%0(\d+)d)?\$")
_DRM_SCHEMES = (
    "widevine",
    "playready",
    "fairplay",
    "clearkey",
    "cenc",
    "mp4protection",
    # Well-known ContentProtection UUIDs (the URI often contains only the UUID).
    "edef8ba9-79d6-4ace-a3c8-27dcd51d21ed",  # Widevine
    "9a04f079-9840-4286-ab92-e65be0885f95",  # PlayReady
    "94ce86fb-07ff-4f43-adb8-93d2fa968ca2",  # FairPlay
    "e2719d58-a985-b3c9-781a-b030af78d30e",  # ClearKey
)


class ManifestError(ValueError):
    """Raised when an MPD cannot be parsed."""


@dataclass(slots=True)
class Representation:
    """One MPD ``Representation``: a single video or audio quality level."""

    id: str
    kind: str = "other"
    mime_type: str = ""
    codecs: str = ""
    bandwidth: int = 0
    width: int | None = None
    height: int | None = None
    base_url: str = ""
    init_url: str | None = None
    segments: list[Segment] = field(default_factory=list)
    # Filled while expanding a Period; used for $Number$ enumerations.
    period_duration: float | None = None
    warning: str = ""

    @property
    def is_video(self) -> bool:
        """Return whether this representation carries video."""
        return self.kind == "video"

    @property
    def is_audio(self) -> bool:
        """Return whether this representation carries audio."""
        return self.kind == "audio"

    @property
    def total_duration(self) -> float | None:
        """Return the summed segment duration in seconds, if any is known."""
        if not self.segments:
            return None
        total = sum(s.duration for s in self.segments if s.duration)
        return round(total, 3) if total else None

    @property
    def label(self) -> str:
        """Build a short label from the id, resolution, bitrate and codecs."""
        parts = [self.id]
        if self.width and self.height:
            parts.append(f"{self.width}x{self.height}")
        if self.bandwidth:
            parts.append(f"{self.bandwidth // 1000} kbps")
        if self.codecs:
            parts.append(self.codecs)
        return " · ".join(parts)


@dataclass
class DashManifest:
    """A parsed MPD: the representations of all its periods plus global flags."""

    base_url: str
    is_live: bool = False
    duration: float | None = None
    representations: list[Representation] = field(default_factory=list)
    has_drm: bool = False
    warnings: list[str] = field(default_factory=list)

    @property
    def video_representations(self) -> list[Representation]:
        """Return the representations classified as video."""
        return [r for r in self.representations if r.is_video]

    @property
    def audio_representations(self) -> list[Representation]:
        """Return the representations classified as audio."""
        return [r for r in self.representations if r.is_audio]

    def by_kind(self, kind: str) -> list[Representation]:
        """Return the representations whose kind exactly matches ``kind``."""
        return [r for r in self.representations if r.kind == kind]


def parse_duration(raw: str | None) -> float | None:
    """Parse an ISO-8601 duration such as ``PT1H2M3.5S`` into seconds."""
    if not raw:
        return None
    match = _ISO_DURATION_RE.match(raw.strip())
    if not match:
        return None
    parts = {key: float(value) for key, value in match.groupdict().items() if value}
    return (
        parts.get("days", 0.0) * 86400
        + parts.get("hours", 0.0) * 3600
        + parts.get("minutes", 0.0) * 60
        + parts.get("seconds", 0.0)
    )


def parse_manifest(text: str, manifest_url: str) -> DashManifest:
    """Parse an MPD document; relative URLs resolve against ``manifest_url``."""
    text = text.removeprefix("\ufeff")
    try:
        # stdlib ElementTree never resolves external entities, and this text is the
        # MPD the browser itself just fetched; defusedxml would only add a dependency.
        root = ET.fromstring(text)  # noqa: S314
    except ET.ParseError as exc:
        raise ManifestError(f"MPD XML 解析失败：{exc}") from exc
    if _local(root.tag) != "MPD":
        raise ManifestError("不是 DASH 清单（根节点不是 MPD）")

    manifest = DashManifest(base_url=manifest_url)
    mpd_base = _resolve_base(root, manifest_url)
    manifest.base_url = mpd_base
    manifest.duration = parse_duration(_attr(root, "mediaPresentationDuration"))
    manifest.is_live = (_attr(root, "type") or "static").lower() == "dynamic"

    periods = _children(root, "Period")
    if not periods:
        manifest.warnings.append("MPD 中没有 Period 节点")
        return manifest

    _parse_periods(manifest, periods, mpd_base)

    if manifest.is_live and not manifest.duration:
        manifest.warnings.append("直播清单没有总时长，分片可能只覆盖当前窗口")
    return manifest


@dataclass(slots=True)
class _AdaptationContext:
    """Inherited state shared by every representation of one ``AdaptationSet``."""

    period: ET.Element
    base_url: str
    kind: str
    period_duration: float | None


def _parse_periods(manifest: DashManifest, periods: list[ET.Element], mpd_base: str) -> None:
    for period in periods:
        period_base = _resolve_base(period, mpd_base)
        period_duration = parse_duration(_attr(period, "duration")) or manifest.duration
        for adapt in _children(period, "AdaptationSet"):
            context = _AdaptationContext(
                period=period,
                base_url=_resolve_base(adapt, period_base),
                kind=_adaptation_kind(adapt),
                period_duration=period_duration,
            )
            for rep_el in _children(adapt, "Representation"):
                rep = _build_representation(rep_el, adapt, context)
                if _has_drm(rep_el, adapt):
                    manifest.has_drm = True
                _record_representation(manifest, rep)


def _record_representation(manifest: DashManifest, rep: Representation) -> None:
    if rep.segments:
        manifest.representations.append(rep)
        if rep.warning:
            manifest.warnings.append(rep.warning)
    else:
        manifest.warnings.append(rep.warning or f"Representation {rep.id} 没有可用分片")


def _build_representation(
    rep_el: ET.Element, adapt: ET.Element, context: _AdaptationContext
) -> Representation:
    rep_base = _resolve_base(rep_el, context.base_url)
    mime = _attr(rep_el, "mimeType") or _attr(adapt, "mimeType") or ""
    rep = Representation(
        id=_attr(rep_el, "id") or f"rep{abs(hash(rep_base)) % 10**6}",
        kind=context.kind or _kind_from_mime(mime),
        mime_type=mime,
        codecs=_attr(rep_el, "codecs") or _attr(adapt, "codecs") or "",
        bandwidth=_int_or_zero(_attr(rep_el, "bandwidth")),
        width=_int_or_none(_attr(rep_el, "width")),
        height=_int_or_none(_attr(rep_el, "height")),
        base_url=rep_base,
        period_duration=context.period_duration,
    )

    template_chain = [
        node
        for node in (
            _child(rep_el, "SegmentTemplate"),
            _child(adapt, "SegmentTemplate"),
            _child(context.period, "SegmentTemplate"),
        )
        if node is not None
    ]
    if template_chain:
        _expand_template(rep, template_chain)
        return rep

    seg_list = _child(rep_el, "SegmentList")
    if seg_list is None:
        seg_list = _child(adapt, "SegmentList")
    if seg_list is not None:
        _expand_segment_list(rep, seg_list)
        return rep

    seg_base = _child(rep_el, "SegmentBase")
    if seg_base is None:
        seg_base = _child(adapt, "SegmentBase")
    if seg_base is not None:
        _expand_segment_base(rep, seg_base)
        return rep

    rep.warning = f"Representation {rep.id} 未声明任何分片信息"
    return rep


def _expand_template(rep: Representation, chain: list[ET.Element]) -> None:
    attrs = _template_attributes(chain)
    timescale = _int_or_zero(attrs.get("timescale")) or 1
    start_raw = _int_or_none(attrs.get("startNumber"))
    start_number = 1 if start_raw is None else start_raw
    media_template = attrs.get("media")
    init_template = attrs.get("initialization")

    if init_template:
        rep.init_url = urljoin(rep.base_url, _expand_uri(init_template, rep, start_number, 0))

    if not media_template:
        rep.warning = f"Representation {rep.id} 的 SegmentTemplate 缺少 media 属性"
        return

    entries = _template_entries(rep, attrs, chain, timescale, start_number)
    if entries is None:
        return
    _append_template_segments(rep, media_template, timescale, entries)


def _template_attributes(chain: list[ET.Element]) -> dict[str, str]:
    attrs: dict[str, str] = {}
    # Lower priority first so representation-level values win.
    for node in reversed(chain):
        attrs.update(node.attrib)
    return attrs


def _first_child_across(chain: list[ET.Element], name: str) -> ET.Element | None:
    for node in chain:
        found = _child(node, name)
        if found is not None:
            return found
    return None


def _template_entries(
    rep: Representation,
    attrs: dict[str, str],
    chain: list[ET.Element],
    timescale: int,
    start_number: int,
) -> list[tuple[int, int, int]] | None:
    timeline = _first_child_across(chain, "SegmentTimeline")
    if timeline is not None:
        return _timeline_entries(timeline, timescale, rep.period_duration, start_number)

    duration_attr = attrs.get("duration")
    if not duration_attr or not rep.period_duration:
        rep.warning = f"Representation {rep.id} 缺少 duration 或清单总时长，无法枚举分片"
        return None
    segment_units = _int_or_zero(duration_attr)
    if segment_units <= 0:
        rep.warning = f"Representation {rep.id} 的 duration 非法"
        return None
    count = math.ceil(rep.period_duration * timescale / segment_units)
    end_number = _int_or_none(attrs.get("endNumber"))
    if end_number is not None:
        count = min(count, end_number - start_number + 1)
    return [(start_number + i, i * segment_units, segment_units) for i in range(max(count, 0))]


def _append_template_segments(
    rep: Representation,
    media_template: str,
    timescale: int,
    entries: list[tuple[int, int, int]],
) -> None:
    for number, time_units, duration_units in entries:
        if len(rep.segments) >= MAX_SEGMENTS:
            rep.warning = f"Representation {rep.id} 分片数超过 {MAX_SEGMENTS}，已截断"
            break
        url = urljoin(rep.base_url, _expand_uri(media_template, rep, number, time_units))
        rep.segments.append(
            Segment(
                idx=len(rep.segments),
                url=url,
                duration=round(duration_units / timescale, 3),
            )
        )


def _timeline_entries(
    timeline: ET.Element,
    timescale: int,
    period_duration: float | None,
    start_number: int,
) -> list[tuple[int, int, int]]:
    """Expand ``S`` nodes into ``(number, time, duration)`` tuples."""
    entries: list[tuple[int, int, int]] = []
    number = start_number
    current_time = 0
    period_units = int(period_duration * timescale) if period_duration else None

    for node in _children(timeline, "S"):
        duration = _int_or_zero(node.get("d"))
        if duration <= 0:
            continue
        if node.get("t") is not None:
            current_time = _int_or_zero(node.get("t"))
        repeat = _int_or_zero(node.get("r")) if node.get("r") is not None else 0
        if repeat >= 0:
            count = repeat + 1
        elif period_units is not None:
            # r="-1" repeats until the end of the Period. The final segment
            # may extend past that boundary, so round up rather than down.
            remaining = period_units - current_time
            count = max(0, (remaining + duration - 1) // duration)
        else:
            count = 1
        for _ in range(count):
            if len(entries) >= MAX_SEGMENTS:
                return entries
            entries.append((number, current_time, duration))
            number += 1
            current_time += duration
    return entries


def _expand_segment_list(rep: Representation, node: ET.Element) -> None:
    timescale = _int_or_zero(node.get("timescale")) or 1
    duration_attr = _int_or_none(node.get("duration"))
    duration = round(duration_attr / timescale, 3) if duration_attr else None

    init = _child(node, "Initialization")
    if init is not None:
        source = init.get("sourceURL")
        if source:
            rep.init_url = urljoin(rep.base_url, source)

    for segment_url in _children(node, "SegmentURL"):
        media = segment_url.get("media")
        if not media:
            continue
        if len(rep.segments) >= MAX_SEGMENTS:
            rep.warning = f"Representation {rep.id} 分片数超过 {MAX_SEGMENTS}，已截断"
            break
        rep.segments.append(
            Segment(
                idx=len(rep.segments),
                url=urljoin(rep.base_url, media),
                duration=duration,
                byte_range=_parse_range(segment_url.get("mediaRange")),
            )
        )


def _expand_segment_base(rep: Representation, node: ET.Element) -> None:
    init = _child(node, "Initialization")
    if init is not None and init.get("sourceURL"):
        rep.init_url = urljoin(rep.base_url, init.get("sourceURL"))

    extra: dict[str, object] = {"segment_base": True}
    index_range = _parse_range(node.get("indexRange"))
    if index_range:
        extra["index_range"] = index_range
    rep.segments.append(Segment(idx=0, url=rep.base_url, extra=extra))


def select_representation(
    manifest: DashManifest,
    kind: str = "video",
    bandwidth: int | None = None,
) -> Representation:
    """Highest-quality representation of ``kind``, optionally capped by bitrate."""
    candidates = manifest.by_kind(kind) or manifest.representations
    if not candidates:
        raise ManifestError(f"清单中没有 {kind} 轨道")
    if bandwidth is not None:
        candidates = [r for r in candidates if r.bandwidth <= bandwidth] or candidates
    return max(candidates, key=lambda r: (r.bandwidth, r.height or 0))


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _children(element: ET.Element, name: str) -> list[ET.Element]:
    return [child for child in element if _local(child.tag) == name]


def _child(element: ET.Element, name: str) -> ET.Element | None:
    for child in element:
        if _local(child.tag) == name:
            return child
    return None


def _attr(element: ET.Element, name: str) -> str | None:
    for key, value in element.attrib.items():
        if _local(key) == name:
            return value
    return None


def _resolve_base(element: ET.Element, parent_base: str) -> str:
    node = _child(element, "BaseURL")
    if node is None or not (node.text or "").strip():
        return parent_base
    return urljoin(parent_base, node.text.strip())


def _expand_uri(template: str, rep: Representation, number: int, time_units: int) -> str:
    values = {
        "RepresentationID": rep.id,
        "Number": number,
        "Bandwidth": rep.bandwidth,
        "Time": time_units,
    }

    def replace(match: re.Match[str]) -> str:
        name, width = match.group(1), match.group(2)
        value = values.get(name)
        if value is None:
            return match.group(0)
        text = str(value)
        return text.zfill(int(width)) if width else text

    return _TEMPLATE_TOKEN_RE.sub(replace, template)


def _parse_range(raw: str | None) -> tuple[int, int] | None:
    if not raw or "-" not in raw:
        return None
    start_text, _, end_text = raw.partition("-")
    try:
        start, end = int(start_text), int(end_text)
    except ValueError:
        return None
    return (start, end) if end >= start else None


def _adaptation_kind(adapt: ET.Element) -> str:
    content_type = (_attr(adapt, "contentType") or "").lower()
    if content_type:
        return content_type.split("/", 1)[0]
    mime = (_attr(adapt, "mimeType") or "").lower()
    if mime:
        return _kind_from_mime(mime)
    codecs = (_attr(adapt, "codecs") or "").lower()
    if codecs.startswith(("stpp", "wvtt")):
        return "text"
    return ""


def _kind_from_mime(mime: str) -> str:
    mime = mime.lower()
    if mime.startswith("video/"):
        return "video"
    if mime.startswith("audio/"):
        return "audio"
    if mime.startswith(("text/", "application/ttml")):
        return "text"
    return "other"


def _has_drm(*elements: ET.Element) -> bool:
    for element in elements:
        for protection in _children(element, "ContentProtection"):
            scheme = (_attr(protection, "schemeIdUri") or "").lower()
            if any(name in scheme for name in _DRM_SCHEMES):
                return True
    return False


def _int_or_none(raw: str | None) -> int | None:
    try:
        return int(raw) if raw is not None else None
    except ValueError:
        return None


def _int_or_zero(raw: str | None) -> int:
    return _int_or_none(raw) or 0
