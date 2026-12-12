"""Real-browser checks: CDP sniffing and the injected page probe.

These are the only tests that launch Chromium; everything else runs headless of a
browser. They are skipped when the Playwright browser build is missing.
"""

import time
from typing import TYPE_CHECKING

import pytest
from support import StaticServer, available_channel

from vcatcher.capture.browser import BrowserOptions, open_browser
from vcatcher.capture.cdp import NetworkSniffer
from vcatcher.capture.injector import install, read_snapshot
from vcatcher.models import MediaKind

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

CHANNEL = available_channel() or "chromium"
pytestmark = pytest.mark.skipif(available_channel() is None, reason="没有可用的浏览器")

PLAIN_PAGE = """<!doctype html><html><head><meta charset="utf-8"><title>普通页</title></head>
<body><video id="v" src="sample.mp4" muted autoplay preload="auto"></video></body></html>"""

MSE_PAGE = """<!doctype html><html><head><meta charset="utf-8"><title>MSE 探针页</title></head>
<body><script>
window.__probeReady = (async () => {
  const video = document.createElement('video');
  video.muted = true;
  document.body.appendChild(video);

  const ms = new MediaSource();
  const url = URL.createObjectURL(ms);
  video.src = url;

  await new Promise((resolve) => ms.addEventListener('sourceopen', resolve, { once: true }));
  const sb = ms.addSourceBuffer('video/mp4; codecs="avc1.42E01E"');
  try { sb.appendBuffer(new Uint8Array([0, 0, 0, 1])); } catch (err) { /* ignore */ }

  try {
    await navigator.requestMediaKeySystemAccess('org.w3.clearkey', [
      { initDataTypes: ['keyids'] },
    ]);
  } catch (err) { /* not fatal for the probe */ }
  return true;
})();
</script></body></html>"""


@pytest.fixture
def site(tmp_path_factory: pytest.TempPathFactory) -> Iterator[str]:
    root = tmp_path_factory.mktemp("browser-site")
    (root / "sample.mp4").write_bytes(b"\x00" * 128)
    (root / "plain.html").write_text(PLAIN_PAGE, encoding="utf-8")
    (root / "mse.html").write_text(MSE_PAGE, encoding="utf-8")
    with StaticServer(root) as server:
        yield server.url()


def browser(tmp_path: Path) -> BrowserOptions:
    return BrowserOptions(profile_dir=tmp_path / "profile", headless=True, channel=CHANNEL)


def wait_for(snapshot_fn, predicate, timeout: float = 15.0):
    deadline = time.monotonic() + timeout
    latest = None
    while time.monotonic() < deadline:
        latest = snapshot_fn()
        if latest is not None and predicate(latest):
            return latest
        time.sleep(0.2)
    return latest


def test_cdp_and_probe_both_observe_plain_mp4(site: str, tmp_path: Path) -> None:
    """One page load, two independent capture layers."""
    with open_browser(browser(tmp_path)) as (context, page):
        install(context)
        sniffer = NetworkSniffer(sniff_all=True)
        sniffer.attach(context, page)
        page.goto(site + "plain.html", wait_until="domcontentloaded")

        observations: list = []
        snapshot = None
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            page.wait_for_timeout(100)
            observations.extend(sniffer.drain())
            snapshot = read_snapshot(page)
            mp4_seen = any(item.url.endswith("sample.mp4") for item in observations)
            element_seen = snapshot is not None and any(
                element.active_url.endswith("sample.mp4") for element in snapshot.elements
            )
            if mp4_seen and element_seen:
                break

    mp4 = [item for item in observations if item.url.endswith("sample.mp4")]
    assert mp4, f"CDP 未观察到 sample.mp4，共 {len(observations)} 条"
    assert mp4[0].kind is MediaKind.MP4
    assert mp4[0].page_url == site + "plain.html"
    assert "user-agent" in mp4[0].headers

    assert snapshot is not None
    assert snapshot.has_mse is False
    assert snapshot.drm_signals == []


def test_probe_hooks_mse_blob_drm_and_wins_the_init_race(site: str, tmp_path: Path) -> None:
    with open_browser(browser(tmp_path)) as (context, page):
        install(context)
        page.goto(site + "mse.html", wait_until="domcontentloaded")

        # add_init_script must beat the inline page script.
        assert page.evaluate("() => typeof window.__vcatcherProbe === 'object'") is True

        snapshot = wait_for(
            lambda: read_snapshot(page),
            lambda snap: bool(snap.sources) and snap.appended_count > 0,
        )

    assert snapshot is not None
    assert snapshot.has_mse is True
    assert snapshot.codecs and "avc1.42E01E" in snapshot.codecs[0]
    assert snapshot.appended_count >= 1
    assert snapshot.appended_bytes >= 4

    mse_blobs = snapshot.mse_blobs
    assert len(mse_blobs) == 1
    blob_url = next(iter(mse_blobs))
    assert blob_url.startswith("blob:")
    assert mse_blobs[blob_url].mse_id is not None
    assert blob_url in snapshot.blob_urls_for_elements()

    # ClearKey negotiation is recorded as a DRM signal.
    assert "org.w3.clearkey" in snapshot.key_systems
    assert "org.w3.clearkey" in snapshot.drm_signals
