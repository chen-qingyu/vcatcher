"""Classify URLs / MIME types into :class:`MediaKind` values.

Rules (first match wins):
    1. ``blob:`` URLs are opaque browser blobs -> BLOB (content must be tapped in-page)
    2. manifest extensions (``.m3u8`` / ``.mpd``) are authoritative
    3. the response ``Content-Type`` (param stripped, lower-cased) is consulted
    4. otherwise the URL path extension decides

Media types that cannot be downloaded directly are still classified, so the UI
can show them; the download pipeline decides what to do.
"""

import re
from urllib.parse import parse_qs, urlsplit

from ..models import MediaKind

_MIME_KINDS: dict[str, MediaKind] = {
    "application/vnd.apple.mpegurl": MediaKind.HLS,
    "application/x-mpegurl": MediaKind.HLS,
    "application/mpegurl": MediaKind.HLS,
    "audio/mpegurl": MediaKind.HLS,
    "audio/x-mpegurl": MediaKind.HLS,
    "application/x-mpegurl+utf8": MediaKind.HLS,
    "application/dash+xml": MediaKind.DASH,
    "video/vnd.mpeg.dash.mpd": MediaKind.DASH,
    "video/mp4": MediaKind.MP4,
    "video/x-m4v": MediaKind.MP4,
    "video/webm": MediaKind.WEBM,
    "video/x-matroska": MediaKind.WEBM,
    "video/x-flv": MediaKind.FLV,
    "video/flv": MediaKind.FLV,
    "video/mp2t": MediaKind.TS,
    "video/mpeg": MediaKind.TS,
    "audio/mp4": MediaKind.AUDIO,
    "audio/m4a": MediaKind.AUDIO,
    "audio/aac": MediaKind.AUDIO,
    "audio/mpeg": MediaKind.AUDIO,
    "audio/ogg": MediaKind.AUDIO,
    "audio/webm": MediaKind.AUDIO,
    "audio/opus": MediaKind.AUDIO,
    "audio/wav": MediaKind.AUDIO,
    "audio/x-wav": MediaKind.AUDIO,
}

_EXT_KINDS: dict[str, MediaKind] = {
    ".m3u8": MediaKind.HLS,
    ".m3u": MediaKind.HLS,
    ".mpd": MediaKind.DASH,
    ".mp4": MediaKind.MP4,
    ".m4v": MediaKind.MP4,
    ".mov": MediaKind.MP4,
    ".webm": MediaKind.WEBM,
    ".mkv": MediaKind.WEBM,
    ".flv": MediaKind.FLV,
    ".f4v": MediaKind.FLV,
    ".ts": MediaKind.TS,
    ".m2ts": MediaKind.TS,
    ".m4s": MediaKind.MP4,
    ".m4a": MediaKind.AUDIO,
    ".aac": MediaKind.AUDIO,
    ".mp3": MediaKind.AUDIO,
    ".ogg": MediaKind.AUDIO,
    ".oga": MediaKind.AUDIO,
    ".opus": MediaKind.AUDIO,
    ".wav": MediaKind.AUDIO,
}

MANIFEST_KINDS = frozenset({MediaKind.HLS, MediaKind.DASH})

# Extensions that usually mean "this is a fragment, not a whole file".
_SEGMENT_EXTENSIONS = frozenset({".ts", ".m4s", ".m4v", ".aac", ".m4a", ".cmfv", ".cmfa", ".mp4a", ".m4f"})

# HLS fMP4 chunks are often served as ``.mp4`` (``<id>_240p_h264_42_…mp4``),
# so the extension alone cannot tell them apart from a real video.
_MP4_SEGMENT_HINTS = re.compile(
    r"(?:^|[._-])(?:init|seg|frag|chunk|h264|h265|hevc|av1)(?:[._-]|$)", re.IGNORECASE
)
# Shaka is given an extension-less endpoint here; its response is an
# ``image/png`` whose roUd chunk contains the M3U8. The optional ``kind``
# query selects a thumbnail VTT on the same path and is not a video manifest.
_WRAPPED_HLS_ENDPOINT = re.compile(r"/api/hls/[^/]+/?$")
# Segment/thumbnail URLs share the prefix (for example ``seg1.png``); they are
# never manifest candidates. The detector additionally verifies the body.
_WRAPPED_NON_MANIFEST_EXTENSIONS = frozenset(_EXT_KINDS) | frozenset(
    {".png", ".jpg", ".jpeg", ".webp", ".gif", ".vtt", ".srt", ".json", ".html", ".js"}
)


def normalize_mime(mime: str | None) -> str:
    """Strip ``Content-Type`` parameters and lower-case the media type."""
    if not mime:
        return ""
    return mime.split(";", 1)[0].strip().lower()


def url_path_extension(url: str) -> str:
    """Return the lower-cased extension of a URL's last path segment."""
    try:
        path = urlsplit(url).path
    except ValueError:
        return ""
    _, _, tail = path.rpartition("/")
    if "." not in tail:
        return ""
    return "." + tail.rsplit(".", 1)[-1].lower()


def classify_url(url: str, mime: str | None = None) -> MediaKind | None:
    """Best-effort media kind for a request URL, or ``None`` if irrelevant."""
    parts = urlsplit(url)
    scheme = parts.scheme.lower()
    if scheme in {"blob", "data"}:
        return _classify_scheme(scheme, mime)

    ext = url_path_extension(url)
    manifest_kind = _manifest_kind(ext)
    if manifest_kind is not None:
        return manifest_kind
    if is_wrapped_hls_candidate(url):
        return MediaKind.HLS

    return _kind_from_mime_or_ext(normalize_mime(mime), ext)


def is_wrapped_hls_candidate(url: str) -> bool:
    """Return whether a URL has the shape of a PNG-wrapped HLS *manifest*.

    URL classification runs before a response body exists, so this only
    narrows the candidate: the detector must still verify the unwrapped text
    starts with ``#EXTM3U`` before creating a task. Segment-like extensions
    and the ``kind=thumbs`` query (case-insensitively) are excluded up front.
    """
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    if not _WRAPPED_HLS_ENDPOINT.search(parts.path):
        return False
    if url_path_extension(url) in _WRAPPED_NON_MANIFEST_EXTENSIONS:
        return False
    params = parse_qs(parts.query, keep_blank_values=True)
    return not any(
        key.casefold() == "kind" and any(value.strip().casefold() == "thumbs" for value in values)
        for key, values in params.items()
    )


def _classify_scheme(scheme: str, mime: str | None) -> MediaKind | None:
    if scheme == "blob":
        return MediaKind.BLOB
    normalized = normalize_mime(mime)
    return _MIME_KINDS.get(normalized) if normalized.startswith(("video/", "audio/")) else None


def _manifest_kind(ext: str) -> MediaKind | None:
    if ext in {".m3u8", ".m3u"}:
        return MediaKind.HLS
    if ext == ".mpd":
        return MediaKind.DASH
    return None


def _kind_from_mime_or_ext(normalized: str, ext: str) -> MediaKind | None:
    if normalized in _MIME_KINDS:
        return _MIME_KINDS[normalized]
    if ext in _EXT_KINDS:
        return _EXT_KINDS[ext]

    # Unknown but clearly audio/video: keep it so the user can still save it.
    if normalized.startswith(("video/", "audio/")):
        return MediaKind.OTHER
    return None


def is_manifest(kind: MediaKind | None) -> bool:
    """Return whether ``kind`` is a manifest (HLS or DASH) kind."""
    return kind in MANIFEST_KINDS


def looks_like_segment(url: str) -> bool:
    """Heuristic used to avoid creating tasks for individual fragments."""
    extension = url_path_extension(url)
    if extension in _SEGMENT_EXTENSIONS:
        return True
    if extension == ".mp4":
        name = urlsplit(url).path.rsplit("/", 1)[-1]
        return bool(_MP4_SEGMENT_HINTS.search(name))
    return False
