"""mitmproxy sidecar: command construction, event tailing, chain integration."""

import json
import shutil
import socket
import time
from typing import TYPE_CHECKING

import pytest
from support import ForwardProxy, StaticServer, free_port

from vcatcher.capture import proxy as proxy_module
from vcatcher.capture.proxy import (
    MitmProxy,
    ProxyError,
    ProxyEventTail,
    _build_command,
    _port_in_use,
    find_mitmdump,
    to_observation,
    upstream_reachable,
)
from vcatcher.config import PROXY_PORTS, ProxySettings
from vcatcher.models import MediaKind

if TYPE_CHECKING:
    from pathlib import Path

MITMDUMP = shutil.which("mitmdump")
requires_mitm = pytest.mark.skipif(not MITMDUMP, reason="mitmdump 未安装（uv sync）")


def proxy_settings(**kwargs: object) -> ProxySettings:
    defaults = {"upstream": "http://127.0.0.1:7890"}
    defaults.update(kwargs)
    return ProxySettings(**defaults)


# --------------------------------------------------------------------------
# command construction
# --------------------------------------------------------------------------
def test_upstream_mode_variants() -> None:
    assert proxy_settings().upstream_mode == "upstream:http://127.0.0.1:7890"
    assert proxy_settings(upstream="").upstream_mode == "regular"
    # Credentials, when needed, live inside the upstream URL.
    with_auth = proxy_settings(upstream="http://user:secret@127.0.0.1:7890")
    assert with_auth.upstream_mode == "upstream:http://user:secret@127.0.0.1:7890"


def test_build_command_wires_chain_and_addon(tmp_path: Path) -> None:
    command = _build_command(
        "mitmdump",
        18081,
        "http://127.0.0.1:7890",
        addon_path=tmp_path / "addon.py",
        confdir=tmp_path / "conf",
    )

    assert command[0] == "mitmdump"
    assert command[command.index("--listen-port") + 1] == "18081"
    assert command[command.index("--listen-host") + 1] == "127.0.0.1"
    assert f"confdir={tmp_path / 'conf'}" in command
    assert command[command.index("--mode") + 1] == "upstream:http://127.0.0.1:7890"
    assert command[command.index("-s") + 1] == str(tmp_path / "addon.py")
    # Body buffering would waste memory on multi-GB videos.
    assert "stream_large_bodies=1k" in command


def test_find_mitmdump_reports_missing(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(proxy_module.shutil, "which", lambda _name: None)
    monkeypatch.setattr(proxy_module.sys, "executable", str(tmp_path / "python.exe"))
    with pytest.raises(ProxyError):
        find_mitmdump()


def test_port_and_upstream_probes() -> None:
    port = free_port()
    assert _port_in_use(port) is False

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(8)  # room for both probes below, nobody accepts
        bound = listener.getsockname()[1]
        assert _port_in_use(bound) is True
        assert upstream_reachable(f"http://127.0.0.1:{bound}") is True

    assert upstream_reachable(f"http://127.0.0.1:{port}", timeout=0.3) is False
    assert upstream_reachable("") is False


# --------------------------------------------------------------------------
# event tail
# --------------------------------------------------------------------------
def write_events(path: Path, *events: dict) -> None:
    with path.open("a", encoding="utf-8") as handle:
        for event in events:
            handle.write(json.dumps(event, ensure_ascii=False) + "\n")


def test_tail_reads_incrementally_and_handles_partial_lines(tmp_path: Path) -> None:
    path = tmp_path / "events.jsonl"
    path.write_text("", encoding="utf-8")
    tail = ProxyEventTail(path)
    assert tail.poll() == []

    write_events(path, {"url": "https://a/1.mp4", "status": 200})
    assert [event["url"] for event in tail.poll()] == ["https://a/1.mp4"]
    assert tail.poll() == []

    # A line split across two writes is only emitted once complete.
    path.open("a", encoding="utf-8").write('{"url": "https://a/2.mp4"')
    assert tail.poll() == []
    path.open("a", encoding="utf-8").write(', "status": 200}\n')
    assert [event["url"] for event in tail.poll()] == ["https://a/2.mp4"]

    # Rewriting the file resets the offset instead of seeking past the end.
    path.write_text("", encoding="utf-8")
    write_events(path, {"url": "https://b/3.mp4", "status": 206})
    assert [event["url"] for event in tail.poll()] == ["https://b/3.mp4"]


def test_tail_skips_malformed_lines(tmp_path: Path) -> None:
    path = tmp_path / "events.jsonl"
    path.write_text('not json\n{"url": "https://a/x.mp4", "status": 200}\n', encoding="utf-8")

    events = ProxyEventTail(path).poll()
    assert len(events) == 1
    assert events[0]["url"] == "https://a/x.mp4"


# --------------------------------------------------------------------------
# event → observation
# --------------------------------------------------------------------------
def event(**kwargs: object) -> dict:
    payload = {
        "url": "https://cdn.example.com/v/movie.mp4",
        "status": 200,
        "content_type": "video/mp4",
        "size": 4096,
        "request_headers": {"User-Agent": "UA/1", "Referer": "https://site/", "Cookie": "a=1"},
        "response_headers": {"Content-Type": "video/mp4", "Server": "cdn"},
    }
    payload.update(kwargs)
    return payload


def test_to_observation_maps_media_event() -> None:
    observation = to_observation(event())
    assert observation is not None
    assert observation.kind is MediaKind.MP4
    assert observation.source == "proxy"
    assert observation.size_bytes == 4096
    assert observation.headers["user-agent"] == "UA/1"
    assert observation.headers["cookie"] == "a=1"
    assert observation.headers["server"] == "cdn"


@pytest.mark.parametrize(
    "payload",
    [
        event(status=404),
        event(status=304),
        event(content_type="text/html", url="https://site/page"),
        event(url="ftp://example.com/a.mp4"),
        {"status": 200},
    ],
)
def test_to_observation_ignores_noise(payload: dict) -> None:
    assert to_observation(payload) is None


def test_to_observation_ignores_a_206_slice_size() -> None:
    observation = to_observation(event(status=206, size=512))
    assert observation is not None
    assert observation.size_bytes is None


def test_to_observation_tolerates_bad_fields() -> None:
    observation = to_observation(
        {"url": "https://cdn/a.ts", "status": "200", "size": "not-a-number", "request_headers": []}
    )
    assert observation is not None
    assert observation.kind is MediaKind.TS
    assert observation.size_bytes is None
    assert observation.headers == {}


# --------------------------------------------------------------------------
# real mitmdump: full chain
# --------------------------------------------------------------------------
PAGE = """<!doctype html><html><head><meta charset="utf-8"><title>代理链页</title></head>
<body><video id="v" src="clip.mp4" width="160" muted autoplay loop></video></body></html>"""


@requires_mitm
def test_chain_browser_to_mitmproxy_to_upstream_captures_media(settings, tmp_path: Path) -> None:
    """Browser → mitmproxy → fake Clash must be visible end to end."""
    from support import available_channel

    from vcatcher.capture.browser import BrowserOptions, open_browser
    from vcatcher.capture.detector import MediaDetector
    from vcatcher.store import Store

    channel = available_channel()
    if channel is None:
        pytest.skip("没有可用的浏览器")

    root = tmp_path / "site"
    root.mkdir()
    (root / "index.html").write_text(PAGE, encoding="utf-8")
    (root / "clip.mp4").write_bytes(bytes(range(256)) * 4)

    with StaticServer(root) as site, ForwardProxy() as clash:
        settings.capture.proxy.upstream = clash.base_url
        mitm = MitmProxy(settings, binary=MITMDUMP)
        events_path = mitm.start()
        try:
            options = BrowserOptions(
                profile_dir=tmp_path / "profile",
                headless=True,
                channel=channel,
                proxy_url=mitm.proxy_url,
                ignore_https_errors=True,
            )
            with open_browser(options) as (_context, page):
                page.goto(site.url("index.html"), wait_until="domcontentloaded")
                # Poll instead of sleeping: the event usually lands within ~200ms.
                deadline = time.monotonic() + 8
                while time.monotonic() < deadline:
                    if "clip.mp4" in events_path.read_text(encoding="utf-8", errors="replace"):
                        break
                    page.wait_for_timeout(100)
        finally:
            mitm.stop()

        observations = [
            observation
            for observation in (to_observation(event) for event in ProxyEventTail(events_path).poll())
            if observation is not None and observation.url.endswith("clip.mp4")
        ]

    # 1) The chain actually forwarded traffic through the fake Clash.
    assert clash.count("clip.mp4") >= 1, clash.state.requests
    # 2) mitmproxy saw the media response and the addon recorded it.
    assert observations, "代理链没有产生媒体事件"
    assert observations[0].kind is MediaKind.MP4
    # 3) The detector turns a proxy event into the same task CDP would create.
    store = Store(settings.db_path)
    detector = MediaDetector(store, settings)
    detector.current_page_url = site.url("index.html")
    task = detector.handle(observations[0])
    assert task is not None
    assert task.source == "proxy"
    assert task.kind is MediaKind.MP4


@requires_mitm
def test_mitmproxy_moves_to_a_free_port(settings) -> None:
    first = PROXY_PORTS.start
    holder = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        holder.bind(("127.0.0.1", first))
    except OSError:
        pytest.skip(f"端口 {first} 已被占用")
    holder.listen(1)
    try:
        mitm = MitmProxy(settings, binary=MITMDUMP)
        mitm.start()
        try:
            assert mitm.port != first
            assert _port_in_use(mitm.port)
        finally:
            mitm.stop()
    finally:
        holder.close()


# --------------------------------------------------------------------------
# settings plumbing
# --------------------------------------------------------------------------
def test_resolve_upstream_prefers_configured_then_detects(monkeypatch) -> None:
    open_urls = {"http://127.0.0.1:7897"}
    monkeypatch.setattr(proxy_module, "upstream_reachable", lambda url, **_: url in open_urls)
    monkeypatch.setattr(
        proxy_module,
        "detect_upstreams",
        lambda ports=(): [port for port in ports if f"http://127.0.0.1:{port}" in open_urls],
    )
    monkeypatch.setattr(proxy_module, "_COMMON_UPSTREAM_PORTS", (7897, 7890))
    resolve = proxy_module.resolve_upstream

    configured = proxy_settings(upstream="http://127.0.0.1:7897")
    assert resolve(configured) == "http://127.0.0.1:7897"

    # Configured port is down -> Clash moved, detection finds the open one.
    moved = proxy_settings(upstream="http://127.0.0.1:7890")
    assert resolve(moved) == "http://127.0.0.1:7897"
    assert resolve(moved, allow_detect=False) == ""

    # Nothing reachable -> run mitmproxy without an upstream.
    open_urls.clear()
    assert resolve(moved) == ""

    # An explicitly empty upstream means "regular mode, always".
    assert resolve(proxy_settings(upstream="")) == ""


def test_download_proxy_follows_capture_proxy(settings) -> None:
    assert settings.download_proxy == ""  # fixture keeps proxy capture off

    settings.capture.proxy.enabled = True
    settings.capture.proxy.upstream = "http://127.0.0.1:7897"
    assert settings.download_proxy == "http://127.0.0.1:7897"

    # An explicit download proxy always wins.
    settings.download.proxy = "socks5://127.0.0.1:1080"
    assert settings.download_proxy == "socks5://127.0.0.1:1080"


def test_download_proxy_uses_only_a_reachable_upstream(settings, monkeypatch) -> None:
    settings.capture.proxy.enabled = True
    settings.capture.proxy.upstream = "http://127.0.0.1:9"

    monkeypatch.setattr(proxy_module, "upstream_reachable", lambda _url, _timeout=1.0: False)
    assert proxy_module.resolve_download_proxy(settings) == ""

    monkeypatch.setattr(proxy_module, "upstream_reachable", lambda _url, _timeout=1.0: True)
    assert proxy_module.resolve_download_proxy(settings) == "http://127.0.0.1:9"

    # An explicit download proxy always wins, reachable or not.
    settings.download.proxy = "socks5://127.0.0.1:1080"
    assert proxy_module.resolve_download_proxy(settings) == "socks5://127.0.0.1:1080"


def test_detect_upstreams_reports_open_ports() -> None:
    port = free_port()
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", port))
        listener.listen(4)
        assert port in proxy_module.detect_upstreams((port,))

    assert proxy_module.detect_upstreams((port,)) == []
