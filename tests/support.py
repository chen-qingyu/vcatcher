"""A local HTTP server for download tests.

Supports Range requests, injected 5xx failures, truncated bodies (to simulate a
dropped connection) and a mode where Range headers are ignored so the
"server does not support resume" path can be exercised.
"""

import contextlib
import functools
import http.client
import http.server
import re
import shutil
import socket
import socketserver
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Self
from urllib.parse import urlsplit

_RANGE_RE = re.compile(r"bytes=(\d+)-(\d*)$")


@dataclass
class ServerState:
    files: dict[str, bytes] = field(default_factory=dict)
    # path -> number of remaining 500 responses
    failures: dict[str, int] = field(default_factory=dict)
    # path -> status code used for those forced failures
    failure_status: dict[str, int] = field(default_factory=dict)
    # path -> queued byte counts for truncated responses
    truncations: dict[str, list[int]] = field(default_factory=dict)
    # path -> status code returned instead of the body (401/403 hotlink blocks)
    status_overrides: dict[str, int] = field(default_factory=dict)
    # path -> Content-Type override (defaults to application/octet-stream)
    content_types: dict[str, str] = field(default_factory=dict)
    ignore_range: bool = False
    requests: list[tuple[str, dict[str, str]]] = field(default_factory=list)

    def add(self, path: str, data: bytes) -> str:
        self.files[path] = data
        return path

    def fail_next(self, path: str, times: int, status: int = 500) -> None:
        self.failures[path] = times
        self.failure_status[path] = status

    def truncate_next(self, path: str, at_bytes: int) -> None:
        self.truncations.setdefault(path, []).append(at_bytes)

    def requests_for(self, path: str) -> list[dict[str, str]]:
        return [headers for name, headers in self.requests if name == path]

    def count(self, path: str) -> int:
        return len(self.requests_for(path))


class _Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "vcatcher-test"
    state: ServerState  # injected via the server instance

    def log_message(self, *args: object) -> None:  # silence test output
        pass

    def do_GET(self) -> None:
        state: ServerState = self.server.state  # type: ignore[attr-defined]
        path = urlsplit(self.path).path
        state.requests.append((path, {k.lower(): v for k, v in self.headers.items()}))

        forced = state.status_overrides.get(path)
        if forced is not None:
            self._empty(forced)
            return

        data = state.files.get(path)
        if data is None:
            self._empty(404)
            return

        remaining_failures = state.failures.get(path, 0)
        if remaining_failures > 0:
            state.failures[path] = remaining_failures - 1
            self._empty(state.failure_status.get(path, 500))
            return

        start, end = 0, len(data) - 1
        status = 200
        range_header = self.headers.get("Range")
        if range_header and not state.ignore_range:
            match = _RANGE_RE.match(range_header.strip())
            if not match:
                self._empty(416, {"Content-Range": f"bytes */{len(data)}"})
                return
            start = int(match.group(1))
            end = int(match.group(2)) if match.group(2) else len(data) - 1
            if start >= len(data) or start > end:
                self._empty(416, {"Content-Range": f"bytes */{len(data)}"})
                return
            status = 206

        body = data[start : end + 1]
        self.send_response(status)
        self.send_header("Content-Type", state.content_types.get(path, "application/octet-stream"))
        self.send_header("Accept-Ranges", "none" if state.ignore_range else "bytes")
        self.send_header("Content-Length", str(len(body)))
        if status == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{len(data)}")
        self.end_headers()

        queued = state.truncations.get(path) or []
        if queued:
            cut = queued.pop(0)
            self.wfile.write(body[:cut])
            self.wfile.flush()
            self.close_connection = True
            return

        self.wfile.write(body)

    def _empty(self, status: int, extra: dict[str, str] | None = None) -> None:
        self.send_response(status)
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.send_header("Content-Length", "0")
        self.end_headers()


class MediaServer:
    """Context manager serving :class:`ServerState` files on 127.0.0.1."""

    def __init__(self) -> None:
        self.state = ServerState()
        self._httpd: http.server.ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.base_url = ""

    def __enter__(self) -> Self:
        self._httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._httpd.state = self.state  # type: ignore[attr-defined]
        # A short poll interval makes shutdown() return almost immediately;
        # the default 0.5s costs half a second per test teardown.
        self._thread = threading.Thread(
            target=self._httpd.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True
        )
        self._thread.start()
        host, port = self._httpd.server_address[:2]
        self.base_url = f"http://{host}:{port}"
        return self

    def __exit__(self, *exc_info: object) -> None:
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
        if self._thread is not None:
            self._thread.join(timeout=5)

    def url(self, path: str) -> str:
        return f"{self.base_url}{path}"


# --------------------------------------------------------------------------
# real media generated with ffmpeg (cached per test session)
# --------------------------------------------------------------------------
@dataclass
class Assets:
    root: Path
    clip: Path
    video_only: Path
    audio_only: Path
    ts_segments: list[Path]
    video_ts_segments: list[Path]
    fmp4_init: Path
    fmp4_segments: list[Path]


def build_assets(ffmpeg: str, root: Path) -> Assets:
    """Generate 2-second test media: progressive, TS segments and fMP4 pieces."""
    from vcatcher.download.ffmpeg import _run_ffmpeg

    def run(*args: str, cwd: Path | None = None) -> None:
        _run_ffmpeg(ffmpeg, ["-y", *args], timeout=180, cwd=cwd)

    keyframes = ("-g", "15", "-keyint_min", "15", "-sc_threshold", "0")
    # Tests only assert container/codec/duration, so favour speed over quality.
    encode = ("-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", *keyframes)

    clip = root / "clip.mp4"
    run(
        "-f",
        "lavfi",
        "-i",
        "testsrc=duration=2:size=320x240:rate=15",
        "-f",
        "lavfi",
        "-i",
        "sine=frequency=440:duration=2",
        *encode,
        "-c:a",
        "aac",
        "-shortest",
        str(clip),
    )

    video_only = root / "video_only.mp4"
    run(
        "-f",
        "lavfi",
        "-i",
        "testsrc=duration=2:size=320x240:rate=15",
        *encode,
        str(video_only),
    )

    audio_only = root / "audio_only.m4a"
    run("-f", "lavfi", "-i", "sine=frequency=440:duration=2", "-c:a", "aac", str(audio_only))

    ts_dir = root / "ts"
    ts_dir.mkdir()
    run(
        "-i",
        str(clip),
        "-c",
        "copy",
        "-f",
        "segment",
        # Real HLS servers hand out segments on one continuous timeline.
        "-segment_time",
        "1",
        "-segment_format",
        "mpegts",
        str(ts_dir / "seg%03d.ts"),
    )

    video_ts_dir = root / "ts_video"
    video_ts_dir.mkdir()
    run(
        "-i",
        str(video_only),
        "-c",
        "copy",
        "-f",
        "segment",
        "-segment_time",
        "1",
        "-segment_format",
        "mpegts",
        str(video_ts_dir / "v%03d.ts"),
    )

    fmp4_dir = root / "fmp4"
    fmp4_dir.mkdir()
    run(
        "-i",
        str(clip),
        "-c",
        "copy",
        "-f",
        "hls",
        "-hls_time",
        "1",
        "-hls_playlist_type",
        "vod",
        "-hls_segment_type",
        "fmp4",
        "-hls_fmp4_init_filename",
        "init.mp4",
        "-hls_segment_filename",
        "frag%03d.m4s",
        "index.m3u8",
        cwd=fmp4_dir,
    )

    return Assets(
        root=root,
        clip=clip,
        video_only=video_only,
        audio_only=audio_only,
        ts_segments=sorted(ts_dir.glob("seg*.ts")),
        video_ts_segments=sorted(video_ts_dir.glob("v*.ts")),
        fmp4_init=fmp4_dir / "init.mp4",
        fmp4_segments=sorted(fmp4_dir.glob("frag*.m4s")),
    )


def ffmpeg_available() -> bool:
    return bool(shutil.which("ffmpeg"))


def free_port() -> int:
    """Ask the OS for an unused port on loopback."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class ProxyState:
    """Records what a fake upstream proxy was asked to forward."""

    def __init__(self) -> None:
        self.requests: list[tuple[str, str, dict[str, str]]] = []

    def count(self, needle: str) -> int:
        return sum(1 for _, target, _ in self.requests if needle in target)


class _ForwardHandler(socketserver.StreamRequestHandler):
    """Absolute-URI GET/POST forwarding plus CONNECT tunnelling."""

    def handle(self) -> None:
        head = self.rfile.readline(65536).decode("latin-1").strip()
        if not head:
            return
        try:
            method, target, _ = head.split(" ", 2)
        except ValueError:
            return

        headers: dict[str, str] = {}
        while True:
            raw = self.rfile.readline(65536).decode("latin-1")
            if raw in ("\r\n", "\n", ""):
                break
            name, _, value = raw.partition(":")
            headers[name.strip().lower()] = value.strip()

        state: ProxyState = self.server.state  # type: ignore[attr-defined]
        state.requests.append((method, target, headers))

        if method.upper() == "CONNECT":
            self._tunnel(target)
        else:
            self._forward(method, target, headers)

    def _forward(self, method: str, target: str, headers: dict[str, str]) -> None:
        parts = urlsplit(target)
        host = parts.hostname or ""
        port = parts.port or (443 if parts.scheme == "https" else 80)
        path = parts.path or "/"
        if parts.query:
            path = f"{path}?{parts.query}"

        length = int(headers.get("content-length") or 0)
        body = self.rfile.read(length) if length else None
        drop = {"proxy-connection", "connection", "host", "content-length"}
        outgoing = {name: value for name, value in headers.items() if name not in drop}
        if length:
            outgoing["content-length"] = str(length)

        connection = http.client.HTTPConnection(host, port, timeout=15)
        try:
            connection.request(method, path, body=body, headers=outgoing)
            response = connection.getresponse()
            payload = response.read()
            self.wfile.write(f"HTTP/1.1 {response.status} {response.reason}\r\n".encode("latin-1"))
            for name, value in response.getheaders():
                if name.lower() in {"connection", "transfer-encoding", "content-length"}:
                    continue
                self.wfile.write(f"{name}: {value}\r\n".encode("latin-1"))
            self.wfile.write(f"Content-Length: {len(payload)}\r\n".encode("latin-1"))
            self.wfile.write(b"Connection: close\r\n\r\n")
            self.wfile.write(payload)
        finally:
            connection.close()

    def _tunnel(self, target: str) -> None:
        host, _, port_text = target.rpartition(":")
        upstream = socket.create_connection((host, int(port_text or 443)), timeout=15)
        try:
            self.wfile.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            self.wfile.flush()
            self._pump(self.connection, upstream)
        finally:
            upstream.close()

    @staticmethod
    def _pump(left: socket.socket, right: socket.socket) -> None:
        def copy(source: socket.socket, sink: socket.socket) -> None:
            with contextlib.suppress(OSError):
                while True:
                    chunk = source.recv(65536)
                    if not chunk:
                        break
                    sink.sendall(chunk)
            with contextlib.suppress(OSError):
                sink.shutdown(socket.SHUT_WR)

        thread = threading.Thread(target=copy, args=(right, left), daemon=True)
        thread.start()
        copy(left, right)
        thread.join(timeout=5)


class ForwardProxy:
    """Fake "Clash": an upstream HTTP proxy that records forwarded requests."""

    def __init__(self) -> None:
        self.state = ProxyState()
        self._server: socketserver.ThreadingTCPServer | None = None
        self._thread: threading.Thread | None = None
        self.base_url = ""

    def __enter__(self) -> Self:
        self._server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), _ForwardHandler)
        self._server.daemon_threads = True
        self._server.state = self.state  # type: ignore[attr-defined]
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        host, port = self._server.server_address[:2]
        self.base_url = f"http://{host}:{port}"
        return self

    def __exit__(self, *exc_info: object) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
        if self._thread is not None:
            self._thread.join(timeout=5)

    def count(self, needle: str) -> int:
        return self.state.count(needle)


def chromium_available() -> bool:
    """Report whether the Playwright Chromium build is installed."""
    try:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as pw:
            return Path(pw.chromium.executable_path).exists()
    except Exception:  # noqa: BLE001 - any failure means "not usable here"
        return False


def available_channel() -> str | None:
    """Return a browser channel the real-browser tests can actually drive."""
    if chromium_available():
        return "chromium"
    from vcatcher.doctor import _system_browser

    for channel in ("msedge", "chrome"):
        if _system_browser(channel)[0]:
            return channel
    return None


class _StaticHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *args: object) -> None:  # silence test output
        pass


class StaticServer:
    """Serve a directory of static files on 127.0.0.1."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self._httpd: http.server.ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.base_url = ""

    def __enter__(self) -> Self:
        handler = functools.partial(_StaticHandler, directory=str(self.root))
        self._httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self._thread = threading.Thread(
            target=self._httpd.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True
        )
        self._thread.start()
        host, port = self._httpd.server_address[:2]
        self.base_url = f"http://{host}:{port}"
        return self

    def __exit__(self, *exc_info: object) -> None:
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
        if self._thread is not None:
            self._thread.join(timeout=5)

    def url(self, name: str = "") -> str:
        return f"{self.base_url}/{name}"
