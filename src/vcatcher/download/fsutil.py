"""File operations that survive Windows' transient sharing violations.

Antivirus scanners, the search indexer and Explorer thumbnails open a file for a
few milliseconds after it is written. On Windows any open handle makes
``Path.replace`` / ``unlink`` fail with ``WinError 32`` ("another program is using
this file"), which is exactly the window a finished ``.part`` file falls into.
Retrying briefly is the standard cure; a *permanent* lock means something else
is really using the file and is left to the caller.
"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pathlib import Path

RETRIES = 6
DELAY = 0.12  # multiplied by the attempt number: 0.12 + 0.24 + ... ≈ 2.5s total


def replace_with_retry(source: Path, target: Path, *, retries: int = RETRIES, delay: float = DELAY) -> None:
    """``Path.replace`` with backoff on transient permission errors."""
    for attempt in range(1, retries + 1):
        try:
            source.replace(target)
        except PermissionError:
            if attempt == retries:
                raise
            time.sleep(delay * attempt)
        else:
            return


def unlink_with_retry(path: Path, *, retries: int = RETRIES, delay: float = DELAY) -> None:
    """Delete a file, tolerating a scanner that still has it open."""
    for attempt in range(1, retries + 1):
        try:
            path.unlink(missing_ok=True)
        except PermissionError:
            if attempt == retries:
                raise
            time.sleep(delay * attempt)
        else:
            return
