"""Environment checks shared by ``vcatcher doctor`` and the local panel.

Each check reports ``ok`` / ``warn`` / ``fail``; only ``fail`` means the tool
cannot work at all (no ffmpeg, unwritable home, missing task database).
"""

import shutil
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .config import Settings
    from .store import Store


@dataclass(slots=True)
class Check:
    """One reported environment check: a name, a status and a human detail."""

    name: str
    status: str  # ok | warn | fail
    detail: str

    @property
    def ok(self) -> bool:
        """Return whether the check did not fail (``warn`` still counts as usable)."""
        return self.status != "fail"

    def to_dict(self) -> dict[str, Any]:
        """Render the check as a JSON-friendly dict for the panel API."""
        return {"name": self.name, "status": self.status, "detail": self.detail}


def run_checks(settings: Settings, store: Store) -> list[Check]:
    """Run every environment check in display order and return the results."""
    checks: list[Check] = []

    def add(name: str, ok: bool, detail: str, *, warn: bool = False) -> None:
        status = "ok" if ok else ("warn" if warn else "fail")
        checks.append(Check(name, status, detail))

    add("Python", sys.version_info >= (3, 14), f"{sys.version.split()[0]}（需要 >=3.14）")

    ffmpeg_ok, ffmpeg_detail = _ffmpeg_status(settings)
    add("ffmpeg", ffmpeg_ok, ffmpeg_detail)

    try:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as pw:
            exe = Path(pw.chromium.executable_path)
        add(
            "Playwright Chromium",
            exe.exists(),
            str(exe) if exe.exists() else f"未安装，执行：{sys.executable} -m playwright install chromium",
            warn=True,
        )
    except Exception as exc:  # noqa: BLE001 - report any import/launch failure
        add(
            "Playwright Chromium",
            False,
            f"不可用：{exc}（pip install playwright 后执行 playwright install chromium）",
        )

    try:
        settings.ensure_dirs()
        settings.output_dir.mkdir(parents=True, exist_ok=True)
        add("目录可写", True, f"{settings.home}")
    except OSError as exc:
        add("目录可写", False, str(exc))

    from .capture.proxy import ProxyError, detect_upstreams, find_mitmdump, upstream_reachable

    try:
        add("mitmdump（代理兜底）", True, find_mitmdump())
    except ProxyError as exc:
        # mitmproxy is a regular dependency now, so absence is a broken env.
        add("mitmdump（代理兜底）", False, str(exc))

    upstream = settings.capture.proxy.upstream
    reachable = upstream_reachable(upstream)
    if reachable:
        detail = f"{upstream} 可连接"
    else:
        candidates = [f"http://127.0.0.1:{port}" for port in detect_upstreams()]
        detail = f"{upstream} 不可连接"
        if candidates:
            detail += (
                f"；检测到本地代理：{', '.join(candidates)}"
                "（抓包时会自动改用，也可用配置项 capture.proxy.upstream 固定）"
            )
        else:
            detail += "；未检测到本地代理，抓包时将以直连模式运行"
    # Clash being off is normal (laptop moved, VPN paused) -> warn, not fail.
    add("上游代理（Clash）", reachable, detail, warn=True)

    try:
        count = sum(store.counts().values())
        add("任务库", True, f"{settings.db_path}（{count} 条任务）")
    except Exception as exc:  # noqa: BLE001
        add("任务库", False, str(exc))

    return checks


def _ffmpeg_status(settings: Settings) -> tuple[bool, str]:
    """Resolve the configured (or PATH) ffmpeg and describe the outcome."""
    configured = settings.ffmpeg.path.strip()
    if configured:
        # An explicit config value must resolve to a real executable (path or PATH entry).
        ok = Path(configured).exists() or shutil.which(configured) is not None
        detail = (
            configured
            if ok
            else f"配置的 ffmpeg 路径不存在：{configured}（可用 `vcatcher config set ffmpeg.path` 改回）"
        )
        return ok, detail
    found = shutil.which("ffmpeg") or ""
    return bool(found), found or "未找到，请安装 ffmpeg 或设置 ffmpeg.path"
