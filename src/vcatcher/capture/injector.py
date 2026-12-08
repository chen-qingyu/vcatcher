"""Page-side probe: inject ``probe.js`` and turn its snapshot into typed data.

The probe covers what CDP cannot observe:

* ``MediaSource`` + ``SourceBuffer`` activity (codecs, append volume)
* ``blob:`` URLs and which object they were created from
* DRM negotiation (``requestMediaKeySystemAccess``, ``setMediaKeys``,
  ``encrypted`` events)
* live ``<video>`` / ``<audio>`` state (src, duration, resolution, buffered)

Parsing is kept in pure functions so it can be tested without a browser.
"""

import logging
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Any

from ..media.classify import normalize_mime

logger = logging.getLogger("vcatcher.probe")

# Widevine / PlayReady / FairPlay are DRM; ClearKey means "keys exist" too.
CLEARKEY = "org.w3.clearkey"
_DRM_KEY_SYSTEMS = {
    "com.widevine.alpha",
    "com.microsoft.playready",
    "com.microsoft.playready.recommendation",
    "com.apple.fps",
    "com.apple.fps.1_0",
    "com.apple.fps.2_0",
    "com.apple.fps.3_0",
    CLEARKEY,
}


@dataclass(slots=True)
class MseSource:
    """One ``MediaSource`` instance and the MIME types it accepted."""

    id: str
    mime_types: list[str] = field(default_factory=list)
    source_buffers: int = 0


@dataclass(slots=True)
class BlobInfo:
    """A ``blob:`` URL and the object-URL metadata observed for it."""

    url: str
    type: str = ""
    size: int | None = None
    mse_id: str | None = None
    revoked: bool = False

    @property
    def is_media_source(self) -> bool:
        """Return whether the blob is backed by a ``MediaSource``."""
        return self.mse_id is not None


@dataclass(slots=True)
class MediaElement:
    """A ``<video>`` or ``<audio>`` element as seen by the probe."""

    tag: str = ""
    src: str = ""
    current_src: str = ""
    duration: float | None = None
    width: int = 0
    height: int = 0
    paused: bool = True
    has_media_keys: bool = False

    @property
    def active_url(self) -> str:
        """Return the URL the element is actually playing."""
        return self.current_src or self.src


@dataclass
class ProbeSnapshot:
    """Everything one probe run reported about the page."""

    sources: dict[str, MseSource] = field(default_factory=dict)
    blobs: dict[str, BlobInfo] = field(default_factory=dict)
    appended_bytes: int = 0
    appended_count: int = 0
    elements: list[MediaElement] = field(default_factory=list)
    key_systems: list[str] = field(default_factory=list)
    supported_key_systems: list[str] = field(default_factory=list)
    encrypted_events: list[dict[str, Any]] = field(default_factory=list)
    media_keys_count: int = 0

    @property
    def has_mse(self) -> bool:
        """Return whether the page used MediaSource at all."""
        return bool(self.sources) or self.appended_count > 0

    @property
    def mse_blobs(self) -> dict[str, BlobInfo]:
        """``blob:`` URLs backed by a MediaSource (i.e. MSE streams)."""
        return {url: info for url, info in self.blobs.items() if info.is_media_source}

    @property
    def codecs(self) -> list[str]:
        """Return the distinct MIME types of every source buffer."""
        seen: list[str] = []
        for source in self.sources.values():
            for mime in source.mime_types:
                if mime not in seen:
                    seen.append(mime)
        return seen

    @property
    def drm_signals(self) -> list[str]:
        """Return the DRM signals seen on the page."""
        signals: list[str] = []
        if self.encrypted_events:
            signals.append("encrypted")
        for key_system in self.supported_key_systems or self.key_systems:
            if key_system in _DRM_KEY_SYSTEMS and key_system not in signals:
                signals.append(key_system)
        if self.media_keys_count and "mediaKeys" not in signals:
            signals.append("mediaKeys")
        return signals

    @property
    def playing_elements(self) -> list[MediaElement]:
        """Return the elements that are playing a real URL."""
        return [el for el in self.elements if not el.paused and el.active_url]

    def blob_urls_for_elements(self) -> set[str]:
        """Return the ``blob:`` URLs currently used by elements."""
        urls: set[str] = set()
        for element in self.elements:
            url = element.active_url
            if url.startswith("blob:"):
                urls.add(url)
        return urls


def _from_payload(payload: Any) -> ProbeSnapshot | None:
    """Build a snapshot from the probe's JSON payload (tolerant of missing keys)."""
    if not isinstance(payload, dict):
        return None

    snapshot = ProbeSnapshot()
    sources = payload.get("sources")
    for source_id, raw in (sources if isinstance(sources, dict) else {}).items():
        if not isinstance(raw, dict):
            continue
        mime_types = [str(m) for m in (raw.get("mimeTypes") or []) if m]
        snapshot.sources[str(source_id)] = MseSource(
            id=str(source_id),
            mime_types=mime_types,
            source_buffers=_as_int(raw.get("sourceBuffers")),
        )

    blobs = payload.get("blobs")
    for url, raw in (blobs if isinstance(blobs, dict) else {}).items():
        if not isinstance(raw, dict):
            continue
        snapshot.blobs[str(url)] = BlobInfo(
            url=str(url),
            type=normalize_mime(raw.get("type")),
            size=_as_int(raw.get("size")) or None,
            mse_id=str(raw["mseId"]) if raw.get("mseId") else None,
            revoked=bool(raw.get("revoked")),
        )

    append = payload.get("append")
    append = append if isinstance(append, dict) else {}
    snapshot.appended_bytes = _as_int(append.get("total"))
    snapshot.appended_count = _as_int(append.get("count"))

    elements = payload.get("elements")
    for raw in elements if isinstance(elements, list) else []:
        if not isinstance(raw, dict):
            continue
        snapshot.elements.append(
            MediaElement(
                tag=str(raw.get("tag") or ""),
                src=str(raw.get("src") or ""),
                current_src=str(raw.get("currentSrc") or ""),
                duration=_as_float(raw.get("duration")),
                width=_as_int(raw.get("width")),
                height=_as_int(raw.get("height")),
                paused=bool(raw.get("paused")),
                has_media_keys=bool(raw.get("hasMediaKeys")),
            )
        )

    drm = payload.get("drm")
    drm = drm if isinstance(drm, dict) else {}
    key_systems = drm.get("keySystems")
    supported = drm.get("supported")
    encrypted = drm.get("encrypted")
    snapshot.key_systems = [str(item) for item in key_systems] if isinstance(key_systems, list) else []
    snapshot.supported_key_systems = [str(item) for item in supported] if isinstance(supported, list) else []
    snapshot.encrypted_events = [
        item for item in (encrypted if isinstance(encrypted, list) else []) if isinstance(item, dict)
    ]
    snapshot.media_keys_count = _as_int(drm.get("mediaKeys"))
    return snapshot


@lru_cache(maxsize=1)
def _probe_source() -> str:
    """Read ``probe.js`` once per process."""
    from importlib.resources import files

    return files("vcatcher.capture").joinpath("probe.js").read_text(encoding="utf-8")


def install(context: Any) -> None:
    """Register the probe for every page/frame created in ``context``."""
    context.add_init_script(script=_probe_source())


def read_snapshot(page: Any) -> ProbeSnapshot | None:
    """Ask the page for its current snapshot; ``None`` if unavailable."""
    try:
        payload = page.evaluate("() => (window.__vcatcherProbe ? window.__vcatcherProbe.snapshot() : null)")
    except Exception as exc:  # noqa: BLE001 - navigation can kill the context
        logger.debug("probe snapshot failed: %s", exc)
        return None
    return _from_payload(payload)


def _as_int(value: Any) -> int:
    try:
        return int(value)
    except TypeError, ValueError:
        return 0


def _as_float(value: Any) -> float | None:
    try:
        result = float(value)
    except TypeError, ValueError:
        return None
    return result if result > 0 else None
