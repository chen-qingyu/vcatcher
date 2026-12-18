"""mitmproxy sidecar: lifecycle, event tailing and event → observation mapping.

mitmproxy runs as a subprocess: it owns an asyncio loop and a large dependency
tree, and a crash there must not take the capture session down. The addon stays
stdlib-only so it runs under whichever Python drives ``mitmdump``.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Self
from urllib.parse import urlsplit

from ..config import (
    PANEL_HOST,
    PROXY_PORTS,
    ProxySettings,
    Settings,
    redact_url_credentials,
    runtime_upstream,
    upstream_mode,
)
from ..media.classify import classify_url
from .cdp import MediaObservation, clean_headers

logger = logging.getLogger("vcatcher.proxy")

_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_START_TIMEOUT = 15.0
_MAX_PARTIAL_LINE = 1 << 20
# Status codes that make a proxied response useless as a media source.
_HTTP_ERROR_STATUS = 400
_HTTP_PARTIAL_CONTENT = 206


class ProxyError(RuntimeError):
    """mitmdump is missing, failed to start, or the listen port is taken."""


def _build_command(
    binary: str,
    port: int,
    upstream: str,
    *,
    addon_path: Path,
    confdir: Path,
) -> list[str]:
    return [
        binary,
        "-q",
        "--listen-host",
        PANEL_HOST,
        "--listen-port",
        str(port),
        "--set",
        f"confdir={confdir}",
        # Only headers matter, so never buffer video bodies in memory.
        "--set",
        "stream_large_bodies=1k",
        "--mode",
        upstream_mode(upstream),
        "-s",
        str(addon_path),
    ]


def _choose_port() -> int:
    """First free port in the mitmproxy range; a busy port is never fatal."""
    for port in PROXY_PORTS:
        if not _port_in_use(port):
            return port
    raise ProxyError(
        f"端口 {PROXY_PORTS.start}–{PROXY_PORTS.stop - 1} 都被占用，无法启动 mitmproxy。"
        "请关闭占用这些端口的程序后重试。"
    )


def find_mitmdump() -> str:
    """Locate mitmdump: PATH, then the interpreter running vcatcher."""
    found = shutil.which("mitmdump")
    if found:
        return found

    scripts = Path(sys.executable).parent
    for name in ("mitmdump.exe", "mitmdump"):
        candidate = scripts / name
        if candidate.exists():
            return str(candidate)

    raise ProxyError(
        "未找到 mitmdump。请运行 `uv sync` 安装依赖，"
        "或用 `pipx install mitmproxy` 后确保 mitmdump 在 PATH 中。"
    )


def _port_in_use(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.3)
        return sock.connect_ex(("127.0.0.1", port)) == 0


def upstream_reachable(upstream: str, timeout: float = 1.0) -> bool:
    """TCP probe of the upstream proxy (Clash), used by ``vcatcher doctor``."""
    if not upstream:
        return False
    parts = urlsplit(upstream if "://" in upstream else f"http://{upstream}")
    host = parts.hostname or "127.0.0.1"
    port = parts.port or (443 if parts.scheme == "https" else 80)
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


# Common local proxy ports: Clash, Clash Verge Rev, V2Ray/Shadowsocks.
_COMMON_UPSTREAM_PORTS = (7890, 7897, 7891, 1080, 10808, 8889)
#: Short connect timeout: a filtered port must not hold up capture startup.
_PROBE_TIMEOUT = 0.35


def detect_upstreams(ports: tuple[int, ...] = _COMMON_UPSTREAM_PORTS) -> list[int]:
    """Open local proxy ports, so ``doctor`` can suggest a working upstream."""
    found: dict[int, bool] = {}

    def probe(port: int) -> None:
        if _port_in_use(port):
            found[port] = True

    # Probe in parallel: a port that silently drops packets costs the whole
    # timeout, and six of those in a row delay the browser by seconds.
    threads = [threading.Thread(target=probe, args=(port,), daemon=True) for port in ports]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=_PROBE_TIMEOUT + 0.3)
    return [port for port in ports if found.get(port)]


def resolve_upstream(config: ProxySettings, *, allow_detect: bool = True) -> str:
    """Pick a usable upstream, adapting to Clash being on a different port.

    Order: configured upstream → common local ports → "" (run without an
    upstream, i.e. mitmproxy forwards directly).
    """
    if not config.upstream:
        return ""
    if upstream_reachable(config.upstream, timeout=_PROBE_TIMEOUT):
        return config.upstream
    if not allow_detect:
        return ""

    configured_port = _port_of(config.upstream)
    candidates = tuple(port for port in _COMMON_UPSTREAM_PORTS if port != configured_port)
    for port in detect_upstreams(candidates):
        candidate = f"http://127.0.0.1:{port}"
        if upstream_reachable(candidate, timeout=_PROBE_TIMEOUT):
            logger.warning("上游 %s 不可用，自动改用 %s", redact_url_credentials(config.upstream), candidate)
            return candidate
    logger.warning("未检测到本地代理，%s 将以直连模式运行", "mitmproxy")
    return ""


def _port_of(url: str) -> int | None:
    parts = urlsplit(url if "://" in url else f"http://{url}")
    return parts.port


def resolve_download_proxy(settings: Settings) -> str:
    """Proxy for downloads: explicit wins, else the upstream only if reachable.

    A stale Clash port must not break a plain download (or playlist enrichment);
    the CLI does the same check before handing work to the pipeline.
    """
    if settings.download.proxy:
        return settings.download.proxy
    if not settings.capture.proxy.enabled:
        return ""
    active = runtime_upstream(settings)
    if active is not None:
        return active
    upstream = settings.capture.proxy.upstream
    return upstream if upstream and upstream_reachable(upstream) else ""


class MitmProxy:
    """Runs one mitmdump instance for the duration of a capture session."""

    def __init__(self, settings: Settings, binary: str | None = None) -> None:
        """Bind settings and resolve the mitmdump binary, without starting it."""
        self.settings = settings
        self.config = settings.capture.proxy
        self.binary = binary or find_mitmdump()
        self.work_dir = settings.proxy_dir
        self.events_path = self.work_dir / "events.jsonl"
        self.addon_path = self.work_dir / "addon.py"
        self.log_path = self.work_dir / "mitmdump.log"
        self._process: subprocess.Popen[bytes] | None = None
        self._log_handle: Any = None
        # Resolved at start(): the listen port and the upstream both adapt to
        # whatever is already running on this machine.
        self.port = PROXY_PORTS.start
        self.upstream = self.config.upstream

    @property
    def proxy_url(self) -> str:
        """Return the browser-facing proxy URL for the resolved listen port."""
        return f"http://{PANEL_HOST}:{self.port}"

    def __enter__(self) -> Self:
        """Start mitmdump when entering the context."""
        self.start()
        return self

    def __exit__(self, *exc_info: object) -> None:
        """Stop mitmdump when leaving the context, even after an error."""
        self.stop()

    def start(self) -> Path:
        """Start mitmdump and return the events file to tail."""
        from importlib.resources import files

        self.work_dir.mkdir(parents=True, exist_ok=True)
        self.addon_path.write_text(
            files("vcatcher.capture").joinpath("mitm_addon.py").read_text(encoding="utf-8"),
            encoding="utf-8",
        )
        # A fresh session starts from zero: truncate instead of appending.
        self.events_path.write_text("", encoding="utf-8")

        # Clash is usually running; if its port moved, follow it.
        self.upstream = resolve_upstream(self.config)
        self.port = _choose_port()
        command = _build_command(
            self.binary,
            self.port,
            self.upstream,
            addon_path=self.addon_path,
            confdir=self.work_dir / "conf",
        )
        logger.info(
            "starting mitmproxy: %s",
            " ".join(redact_url_credentials(argument) for argument in command[1:]),
        )

        env = dict(os.environ, VCATCHER_PROXY_EVENTS=str(self.events_path))
        self._log_handle = self.log_path.open("ab")
        try:
            self._process = subprocess.Popen(  # noqa: S603 - fixed argv, local binary
                command,
                stdout=self._log_handle,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                env=env,
                cwd=str(self.work_dir),
                creationflags=_CREATE_NO_WINDOW,
            )
        except OSError as exc:
            self._close_log()
            raise ProxyError(f"无法启动 mitmdump：{exc}") from exc

        self._wait_until_listening()
        logger.info(
            "mitmproxy listening on %s (upstream mode %s)",
            self.proxy_url,
            redact_url_credentials(upstream_mode(self.upstream)),
        )
        return self.events_path

    def _wait_until_listening(self) -> None:
        deadline = time.monotonic() + _START_TIMEOUT
        while time.monotonic() < deadline:
            assert self._process is not None
            if self._process.poll() is not None:
                raise ProxyError(
                    f"mitmdump 启动失败（退出码 {self._process.returncode}）：{self._log_tail()}"
                )
            if _port_in_use(self.port):
                return
            time.sleep(0.15)
        raise ProxyError(f"mitmdump 在 {_START_TIMEOUT:.0f}s 内没有监听 {self.port}：{self._log_tail()}")

    def stop(self) -> None:
        """Terminate mitmdump and close the log file, tolerating a dead child."""
        process = self._process
        self._process = None
        if process is not None and process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
        self._close_log()

    def _close_log(self) -> None:
        if self._log_handle is not None:
            try:
                self._log_handle.close()
            finally:
                self._log_handle = None

    def _log_tail(self, limit: int = 800) -> str:
        try:
            text = self.log_path.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            return "(无日志)"
        return text[-limit:] or "(日志为空)"


class ProxyEventTail:
    """Incrementally read JSON lines written by the addon."""

    def __init__(self, path: Path) -> None:
        """Track the read offset and the trailing partial line of ``path``."""
        self.path = path
        self._offset = 0
        self._buffer = ""

    def poll(self) -> list[dict[str, Any]]:
        """Return the complete events appended since the previous poll."""
        try:
            stat = self.path.stat()
        except OSError:
            return []
        if stat.st_size < self._offset:  # truncated/rotated under us
            self._offset = 0
            self._buffer = ""
        if stat.st_size == self._offset:
            return []

        with self.path.open("rb") as handle:
            handle.seek(self._offset)
            chunk = handle.read()
            self._offset = handle.tell()

        text = self._buffer + chunk.decode("utf-8", errors="replace")
        lines = text.split("\n")
        self._buffer = lines.pop()  # trailing partial line (usually "")
        if len(self._buffer) > _MAX_PARTIAL_LINE:
            self._buffer = ""

        events: list[dict[str, Any]] = []
        for raw_line in lines:
            line = raw_line.strip()
            if not line:
                continue
            try:
                payload = json.loads(line)
            except json.JSONDecodeError:
                logger.debug("skipping malformed proxy event: %r", line[:120])
                continue
            if isinstance(payload, dict):
                events.append(payload)
        return events


@dataclass(slots=True)
class ProxyEvent:
    """One media response reported by the mitmproxy addon."""

    url: str
    status: int
    content_type: str
    size: int | None
    request_headers: dict[str, str]

    @classmethod
    def from_payload(cls, payload: dict[str, Any]) -> ProxyEvent | None:
        """Build an event from a JSON payload, or return ``None`` if unusable."""
        url = str(payload.get("url") or "")
        if not url.lower().startswith(("http://", "https://")):
            return None
        try:
            status = int(payload.get("status") or 0)
        except TypeError, ValueError:
            status = 0
        size = payload.get("size")
        try:
            size_value = int(size) if size is not None else None
        except TypeError, ValueError:
            size_value = None
        headers = payload.get("request_headers")
        return cls(
            url=url,
            status=status,
            content_type=str(payload.get("content_type") or ""),
            size=size_value if size_value and size_value > 0 else None,
            request_headers=clean_headers(headers if isinstance(headers, dict) else {}),
        )


def to_observation(payload: dict[str, Any]) -> MediaObservation | None:
    """Convert one addon event into the same shape CDP produces."""
    event = ProxyEvent.from_payload(payload)
    if event is None:
        return None
    if event.status >= _HTTP_ERROR_STATUS or event.status in {204, 304}:
        return None

    kind = classify_url(event.url, event.content_type)
    if kind is None:
        return None

    headers = dict(event.request_headers)
    for name, value in clean_headers(payload.get("response_headers") or {}).items():
        headers.setdefault(name, value)

    return MediaObservation(
        url=event.url,
        kind=kind,
        mime=event.content_type,
        status=event.status,
        # A 206 body is one slice; its Content-Length is not the media size.
        size_bytes=None if event.status == _HTTP_PARTIAL_CONTENT else event.size,
        headers=headers,
        source="proxy",
        # Proxy events carry no page context; the detector merges it from CDP.
        page_url="",
        title="",
    )
