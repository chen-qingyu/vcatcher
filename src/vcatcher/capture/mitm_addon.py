"""mitmdump addon: emit media responses as JSON lines.

Loaded with ``mitmdump -s addon.py``. Deliberately stdlib-only and
self-contained, so it works no matter which Python runs mitmdump.

Only metadata is written (URL, status, headers, content length) — never bodies.
The receiving process re-classifies everything with the full rules.
"""

import json
import os
import threading
from pathlib import Path
from typing import Any

_EVENTS_PATH = os.environ.get("VCATCHER_PROXY_EVENTS", "")
_LOCK = threading.Lock()

_MEDIA_TYPES = (
    "video/",
    "audio/",
    "application/vnd.apple.mpegurl",
    "application/x-mpegurl",
    "application/mpegurl",
    "application/dash+xml",
)

# URL suffixes worth reporting even when the content type is generic.
_MEDIA_SUFFIXES = (
    ".m3u8",
    ".m3u",
    ".mpd",
    ".mp4",
    ".m4v",
    ".m4s",
    ".m4a",
    ".webm",
    ".flv",
    ".ts",
    ".m2ts",
    ".aac",
    ".mp3",
    ".ogg",
    ".oga",
    ".opus",
    ".wav",
)


def _looks_interesting(flow: Any) -> bool:
    response = flow.response
    if response is None:
        return False
    content_type = (response.headers.get("content-type") or "").lower()
    if content_type.startswith(_MEDIA_TYPES):
        return True
    path = flow.request.path.split("?", 1)[0].lower()
    # Some HLS providers wrap extension-less manifests in an image/png body.
    if path.startswith("/api/hls/") and not path.endswith(".png"):
        return True
    return path.endswith(_MEDIA_SUFFIXES)


def _header_dict(headers: Any) -> dict[str, str]:
    # HTTP/2 pseudo headers are not useful downstream.
    return {str(k).lower(): str(v) for k, v in headers.items() if not str(k).startswith(":")}


def _append(payload: Any) -> None:
    if not _EVENTS_PATH:
        return
    line = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    with _LOCK:
        try:
            with Path(_EVENTS_PATH).open("a", encoding="utf-8") as handle:
                handle.write(line + "\n")
        except OSError:
            # Never let logging break the proxy.
            pass


def response(flow: Any) -> None:
    """Mitmproxy hook: called once per completed response."""
    if not _EVENTS_PATH or not _looks_interesting(flow):
        return

    response = flow.response
    length = response.headers.get("content-length")
    try:
        size = int(length) if length is not None else None
    except TypeError, ValueError:
        size = None

    _append(
        {
            "url": flow.request.pretty_url,
            "method": flow.request.method,
            "status": int(response.status_code),
            "content_type": response.headers.get("content-type", ""),
            "size": size if size and size > 0 else None,
            "request_headers": _header_dict(flow.request.headers),
            "response_headers": _header_dict(response.headers),
        }
    )
