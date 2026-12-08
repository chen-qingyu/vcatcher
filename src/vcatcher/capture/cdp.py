"""Translate Chrome DevTools Protocol network events into media observations.

This module deliberately knows nothing about Playwright types: the handlers take
plain CDP payloads, which keeps them unit-testable without launching a browser.
``attach()`` is the only Playwright-aware part.

Observed requests are buffered; the caller drains the buffer from its own loop
so that classification, playlist parsing and database writes never run inside a
CDP event callback.
"""

import logging
from collections import deque
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from ..media.classify import classify_url, looks_like_segment

if TYPE_CHECKING:
    from ..models import MediaKind

logger = logging.getLogger("vcatcher.capture")

# Resource types that can never carry media; skip them to keep the map small.
_STATIC_RESOURCE_TYPES = frozenset({"Image", "Stylesheet", "Script", "Font", "Manifest"})
_ALLOWED_SCHEMES = ("http://", "https://", "blob:", "data:")
_MAX_PENDING = 4000
_HTTP_BAD_REQUEST = 400
_HTTP_PARTIAL_CONTENT = 206


@dataclass(slots=True)
class MediaObservation:
    """One candidate media response seen on the wire."""

    url: str
    kind: MediaKind
    mime: str = ""
    status: int = 0
    size_bytes: int | None = None
    headers: dict[str, str] = field(default_factory=dict)
    page_url: str = ""
    title: str = ""
    source: str = "cdp"
    resource_type: str = ""
    from_cache: bool = False


@dataclass
class _Pending:
    url: str
    headers: dict[str, str]
    resource_type: str
    page_url: str
    title: str
    kind: MediaKind | None = None
    emitted: bool = False


class NetworkSniffer:
    """Accumulates CDP events and hands out :class:`MediaObservation` items."""

    def __init__(self, *, sniff_all: bool = True, max_pending: int = _MAX_PENDING) -> None:
        """Store the pending-request map and the shared page context."""
        self.sniff_all = sniff_all
        self._pending: dict[str, _Pending] = {}
        self._ignored: set[str] = set()
        self._ignored_order: deque[str] = deque()
        self._buffer: deque[MediaObservation] = deque()
        self._max_pending = max_pending
        # Refreshed by the capture loop; callbacks must not touch Playwright.
        self.current_page_url = ""
        self.current_title = ""
        # Keep a strong reference so the CDP listeners stay alive.
        self.session: Any | None = None

    def attach(self, context: Any, page: Any) -> None:
        """Enable the Network domain on a CDP session for ``page``."""
        self.current_page_url = page.url
        session = context.new_cdp_session(page)
        session.on("Network.requestWillBeSent", self.on_request)
        session.on("Network.requestWillBeSentExtraInfo", self.on_extra_info)
        session.on("Network.responseReceived", self.on_response)
        session.on("Network.loadingFinished", self.on_loading_finished)
        session.on("Network.loadingFailed", self.on_loading_failed)
        session.send("Network.enable", {})
        self.session = session

    def drain(self) -> list[MediaObservation]:
        """Remove and return the observations buffered since the last drain."""
        items = list(self._buffer)
        self._buffer.clear()
        return items

    @property
    def pending_count(self) -> int:
        """Count the requests still waiting for a response."""
        return len(self._pending)

    def on_request(self, params: dict[str, Any]) -> None:
        """Track a request that may later produce a media response."""
        request_id = str(params.get("requestId") or "")
        if not request_id:
            return
        request = params.get("request") or {}
        url = str(request.get("url") or "")
        if not url or not url.lower().startswith(_ALLOWED_SCHEMES):
            self._ignore(request_id)
            return

        resource_type = str(params.get("type") or "")
        kind = classify_url(url)
        if kind is None:
            if resource_type in _STATIC_RESOURCE_TYPES:
                self._ignore(request_id)
                return
            # Strict mode: only media requests/URLs. Sniff-all lets the response
            # Content-Type decide, which catches extension-less endpoints.
            if not self.sniff_all and resource_type != "Media" and not looks_like_segment(url):
                self._ignore(request_id)
                return

        self._evict_if_needed()
        self._pending[request_id] = _Pending(
            url=url,
            headers=clean_headers(request.get("headers")),
            resource_type=resource_type,
            page_url=str(params.get("documentURL") or self.current_page_url),
            title=self.current_title,
            kind=kind,
        )

    def on_extra_info(self, params: dict[str, Any]) -> None:
        """``requestWillBeSentExtraInfo`` carries Cookie and raw header casing."""
        request_id = str(params.get("requestId") or "")
        pending = self._pending.get(request_id)
        if pending is None:
            return
        pending.headers.update(clean_headers(params.get("headers")))

    def on_response(self, params: dict[str, Any]) -> None:
        """Record a media response and buffer it for the capture loop."""
        request_id = str(params.get("requestId") or "")
        pending = self._pending.get(request_id)
        response = params.get("response") or {}
        url = str(response.get("url") or (pending.url if pending else ""))
        if not url:
            return

        mime = str(response.get("mimeType") or "")
        status = _int_or_zero(response.get("status"))
        response_headers = clean_headers(response.get("headers"))
        content_type = response_headers.get("content-type", "")
        if content_type and not mime:
            mime = content_type

        kind = classify_url(url, mime or content_type)
        if kind is None and pending is not None:
            kind = pending.kind
        if kind is None:
            self._pending.pop(request_id, None)
            self._ignored.discard(request_id)
            return
        if pending is None and request_id in self._ignored:
            # The request was filtered on purpose (image/css/etc).
            return
        if status >= _HTTP_BAD_REQUEST or status in {204, 304}:
            logger.debug("skip %s %s (HTTP %s)", kind.value, url, status)
            self._pending.pop(request_id, None)
            self._ignored.discard(request_id)
            return

        if pending is None:
            pending = _Pending(
                url=url,
                headers={},
                resource_type="",
                page_url=str(params.get("documentURL") or self.current_page_url),
                title=self.current_title,
            )
            self._pending[request_id] = pending

        merged_headers = dict(pending.headers)
        for key, value in response_headers.items():
            merged_headers.setdefault(key, value)

        # A 206 body is one slice, so its Content-Length is not the media size.
        size_bytes = None if status == _HTTP_PARTIAL_CONTENT else _content_length(response_headers)

        self._buffer.append(
            MediaObservation(
                url=url,
                kind=kind,
                mime=mime or content_type,
                status=status,
                size_bytes=size_bytes,
                headers=merged_headers,
                page_url=pending.page_url or self.current_page_url,
                title=pending.title or self.current_title,
                source="blob" if url.startswith("blob:") else "cdp",
                resource_type=pending.resource_type,
                from_cache=bool(response.get("fromDiskCache") or response.get("fromServiceWorker")),
            )
        )
        pending.emitted = True

    def on_loading_finished(self, params: dict[str, Any]) -> None:
        """Emit an observation for responses we only saw at completion time."""
        request_id = str(params.get("requestId") or "")
        self._ignored.discard(request_id)
        pending = self._pending.pop(request_id, None)
        if pending is None or pending.emitted or pending.kind is None:
            return
        self._buffer.append(
            MediaObservation(
                url=pending.url,
                kind=pending.kind,
                headers=dict(pending.headers),
                size_bytes=_int_or_zero(params.get("encodedDataLength")) or None,
                page_url=pending.page_url or self.current_page_url,
                title=pending.title or self.current_title,
                source="blob" if pending.url.startswith("blob:") else "cdp",
                resource_type=pending.resource_type,
            )
        )

    def on_loading_failed(self, params: dict[str, Any]) -> None:
        """Drop a failed request, keeping a debug trace of it."""
        request_id = str(params.get("requestId") or "")
        self._ignored.discard(request_id)
        pending = self._pending.pop(request_id, None)
        if pending is not None:
            logger.debug("request failed: %s (%s)", pending.url, params.get("errorText") or "unknown")

    def _ignore(self, request_id: str) -> None:
        """Remember filtered-out requests so their responses are not revived."""
        self._ignored.add(request_id)
        self._ignored_order.append(request_id)
        while len(self._ignored_order) > self._max_pending:
            self._ignored.discard(self._ignored_order.popleft())

    def _evict_if_needed(self) -> None:
        while len(self._pending) >= self._max_pending:
            oldest = next(iter(self._pending))
            self._pending.pop(oldest, None)


def clean_headers(raw: Any) -> dict[str, str]:
    """Normalise CDP header dicts: lower-case names, drop HTTP/2 pseudo headers."""
    if not isinstance(raw, dict):
        return {}
    cleaned: dict[str, str] = {}
    for key, value in raw.items():
        name = str(key).strip().lower()
        if not name or name.startswith(":"):
            continue
        cleaned[name] = str(value)
    return cleaned


def _content_length(headers: dict[str, str]) -> int | None:
    raw = headers.get("content-length")
    if raw is None:
        return None
    try:
        value = int(raw)
    except ValueError:
        return None
    return value if value > 0 else None


def _int_or_zero(raw: Any) -> int:
    try:
        return int(raw)
    except TypeError, ValueError:
        return 0
