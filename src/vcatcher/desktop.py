"""Hand files and folders to the desktop: default app or file manager."""

from __future__ import annotations

import os
import subprocess
import sys
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pathlib import Path


def open_path(target: Path) -> None:
    """Hand a file to the desktop's default application."""
    if sys.platform.startswith("win"):
        os.startfile(str(target))  # type: ignore[attr-defined] # noqa: S606
        return
    opener = "open" if sys.platform == "darwin" else "xdg-open"
    subprocess.Popen(  # noqa: S603 - fixed literal opener, path came from our own task record
        [opener, str(target)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def reveal_path(target: Path, *, select: bool) -> None:
    """Show ``target`` in the OS file manager, selecting it when possible."""
    if sys.platform.startswith("win"):
        # explorer expects its own quoting: ``/select,"<path>"``. Passing a
        # list lets subprocess quote the whole switch, which makes explorer
        # ignore the path and open Documents instead.
        command = f'explorer /select,"{target}"' if select and target.is_file() else f'explorer "{target}"'
        # explorer.exe returns a non-zero code even on success; never wait on it.
        subprocess.Popen(command, close_fds=True)  # noqa: S603
        return
    if sys.platform == "darwin":
        args = ["open", "-R", str(target)] if select else ["open", str(target)]
    else:
        folder = target.parent if target.is_file() else target
        args = ["xdg-open", str(folder)]
    subprocess.Popen(  # noqa: S603 - argv is built from fixed literals right above
        args,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
