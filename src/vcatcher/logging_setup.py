"""Logging setup: coloured console output plus a rotating local log file."""

import logging
from logging.handlers import RotatingFileHandler
from typing import TYPE_CHECKING

from rich.console import Console
from rich.logging import RichHandler

if TYPE_CHECKING:
    from pathlib import Path

    from .config import Settings

CONSOLE_FORMAT = "%(message)s"
FILE_FORMAT = "%(asctime)s %(levelname)-7s %(name)s: %(message)s"


def setup_logging(
    settings: Settings,
    *,
    verbose: bool = False,
    log_file: Path | None = None,
) -> Path:
    """Configure the root logger and return the active log file path.

    Repeated calls are safe: existing handlers are removed first, which makes
    this usable from both the CLI entry point and tests.
    """
    level = logging.DEBUG if verbose else logging.INFO

    root = logging.getLogger()
    root.setLevel(level)
    for handler in list(root.handlers):
        root.removeHandler(handler)
        handler.close()

    console = Console(stderr=True)
    rich_handler = RichHandler(
        console=console,
        rich_tracebacks=True,
        show_path=False,
        markup=False,
    )
    rich_handler.setLevel(level)
    rich_handler.setFormatter(logging.Formatter(CONSOLE_FORMAT))
    root.addHandler(rich_handler)

    target = log_file or (settings.log_dir / "vcatcher.log")
    target.parent.mkdir(parents=True, exist_ok=True)
    file_handler = RotatingFileHandler(target, maxBytes=5 * 1024 * 1024, backupCount=5, encoding="utf-8")
    file_handler.setLevel(level)
    file_handler.setFormatter(logging.Formatter(FILE_FORMAT))
    root.addHandler(file_handler)

    # httpx/httpcore info logs are noisy while sniffing network traffic.
    logging.getLogger("httpx").setLevel(max(level, logging.WARNING))
    logging.getLogger("httpcore").setLevel(max(level, logging.WARNING))
    return target
