"""Download engine: HTTP transfers, throttling and progress reporting."""

from .client import Downloader, DownloadError, DownloadResult, SegmentResult, build_headers
from .limiter import RateLimiter
from .progress import ProgressCallback, ProgressEvent, ProgressTracker

__all__ = [
    "DownloadError",
    "DownloadResult",
    "Downloader",
    "ProgressCallback",
    "ProgressEvent",
    "ProgressTracker",
    "RateLimiter",
    "SegmentResult",
    "build_headers",
]

