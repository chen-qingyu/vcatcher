"""Playwright browser lifecycle for capture sessions.

Uses a persistent profile so logins/consent choices survive between runs.
``channel = "chrome" | "msedge"`` drives an installed system browser instead of
the bundled build, which is what most sites need for H.264/AAC. The dataclass
default stays ``chromium`` so tests can rely on the Playwright build; the
application default comes from ``capture.channel``.
"""

import contextlib
from contextlib import contextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING

from playwright.sync_api import (
    BrowserContext,
    Page,
    sync_playwright,
)
from playwright.sync_api import (
    Error as PlaywrightError,
)

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

BROWSER_CHANNELS = ("chromium", "chrome", "msedge")

#: Injected before any page script: hides the CDP marker Chromium exposes.
_STEALTH_SCRIPT = """Object.defineProperty(navigator, "webdriver", { get: () => false });"""


class BrowserLaunchError(RuntimeError):
    """Raised when the browser cannot be started, with an actionable hint."""


@dataclass(slots=True)
class BrowserOptions:
    """Launch options for one persistent capture browser profile."""

    profile_dir: Path
    headless: bool = False
    channel: str = "chromium"
    executable_path: str = ""
    width: int = 1280
    height: int = 800
    locale: str = "zh-CN"
    # "http://127.0.0.1:8081" when the mitmproxy sidecar is in front.
    proxy_url: str = ""
    # mitmproxy re-signs TLS, so the capture profile must not pin certificates.
    ignore_https_errors: bool = False


@contextmanager
def open_browser(options: BrowserOptions) -> Iterator[tuple[BrowserContext, Page]]:
    """Launch a persistent Chromium context and yield ``(context, page)``."""
    if options.channel not in BROWSER_CHANNELS:
        raise BrowserLaunchError(
            f"不支持的浏览器 channel：{options.channel!r}，可选：{', '.join(BROWSER_CHANNELS)}"
        )
    options.profile_dir.mkdir(parents=True, exist_ok=True)

    launch_kwargs: dict[str, object] = {
        "user_data_dir": str(options.profile_dir),
        "headless": options.headless,
        "viewport": {"width": options.width, "height": options.height},
        "locale": options.locale,
        "accept_downloads": False,
        # Playwright disables the Chromium sandbox by default, which makes Edge
        # show a "unsupported command-line flag: --no-sandbox" infobar.
        "chromium_sandbox": True,
        "args": [
            f"--window-size={options.width},{options.height}",
            "--autoplay-policy=no-user-gesture-required",
        ],
    }
    if options.channel != "chromium":
        launch_kwargs["channel"] = options.channel
    if options.executable_path:
        launch_kwargs["executable_path"] = options.executable_path
    if options.proxy_url:
        launch_kwargs["proxy"] = {"server": options.proxy_url}
        launch_kwargs["ignore_https_errors"] = options.ignore_https_errors
        # Chromium silently bypasses the proxy for localhost; force loopback
        # through the chain too, otherwise local test pages are never observed.
        launch_kwargs["args"].append("--proxy-bypass-list=<-loopback>")  # type: ignore[union-attr]

    with sync_playwright() as pw:
        try:
            context = pw.chromium.launch_persistent_context(**launch_kwargs)  # type: ignore[arg-type]
        except PlaywrightError as exc:
            raise BrowserLaunchError(_launch_hint(options, exc)) from exc

        try:
            page = context.pages[0] if context.pages else context.new_page()
            page.set_default_timeout(15_000)
            # Hide the automation marker from page scripts. Doing it here instead of
            # with --disable-blink-features=AutomationControlled keeps the flag off the
            # command line, where Edge shows an "unsupported flag" infobar for it.
            context.add_init_script(script=_STEALTH_SCRIPT)
            yield context, page
        finally:
            with contextlib.suppress(PlaywrightError):
                context.close()


def _launch_hint(options: BrowserOptions, exc: PlaywrightError) -> str:
    message = str(exc).strip().splitlines()[0] if str(exc).strip() else repr(exc)
    if "Executable doesn't exist" in message or "install" in message.lower():
        return f"浏览器未安装：先运行 `uv run playwright install chromium`。\n原始错误：{message}"
    if options.channel != "chromium":
        return (
            f"无法启动 {options.channel}：{message}\n"
            '请确认该浏览器已安装；或把配置 capture.channel 改回 "chromium"。'
        )
    return f"无法启动 Chromium：{message}"
