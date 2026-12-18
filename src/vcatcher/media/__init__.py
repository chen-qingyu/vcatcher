"""Media recognition: URL/MIME classification plus HLS/DASH manifest parsing."""

from .classify import (
    classify_url,
    is_manifest,
    is_wrapped_hls_candidate,
    looks_like_segment,
    normalize_mime,
)
from .dash import (
    DashManifest,
    ManifestError,
    Representation,
    parse_duration,
    parse_manifest,
    select_representation,
)
from .hls import (
    HlsPlaylist,
    KeyInfo,
    PlaylistError,
    Rendition,
    Variant,
    parse_attributes,
    parse_playlist,
    select_audio_rendition,
    select_variant,
)

__all__ = [
    "DashManifest",
    "HlsPlaylist",
    "KeyInfo",
    "ManifestError",
    "PlaylistError",
    "Rendition",
    "Representation",
    "Variant",
    "classify_url",
    "is_manifest",
    "is_wrapped_hls_candidate",
    "looks_like_segment",
    "normalize_mime",
    "parse_attributes",
    "parse_duration",
    "parse_manifest",
    "parse_playlist",
    "select_audio_rendition",
    "select_representation",
    "select_variant",
]
