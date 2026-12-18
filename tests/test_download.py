import struct
import time
import zlib
from pathlib import Path
from typing import TYPE_CHECKING

import httpx
import pytest
from support import MediaServer

from vcatcher.download import client as client_module
from vcatcher.download import fsutil
from vcatcher.download.client import Downloader, DownloadError, build_headers
from vcatcher.download.hls_crypto import (
    DecryptError,
    _decrypt_bytes,
    _looks_plaintext,
    parse_iv,
)
from vcatcher.download.limiter import RateLimiter
from vcatcher.models import Segment

if TYPE_CHECKING:
    from collections.abc import Iterator

    from vcatcher.download.progress import ProgressEvent

PAYLOAD = bytes(range(256)) * 16  # 4 KiB, deterministic


def png_wrapped(payload: bytes, *, compressed: bool = False) -> bytes:
    """Wrap bytes the way rou.video's /api/hls and .png segment endpoints do."""
    flags = 1 if compressed else 0
    body = zlib.compress(payload) if compressed else payload
    chunk = b"roUd" + bytes([flags]) + body
    return b"\x89PNG\r\n\x1a\n" + struct.pack(">I", len(body) + 1) + chunk + b"\x00\x00\x00\x00"


@pytest.fixture
def server():
    with MediaServer() as instance:
        yield instance


@pytest.fixture
def settings(settings, monkeypatch):
    # Timing constants are fixed; shrink them so retry/pacing tests stay fast.
    for module in (client_module,):
        monkeypatch.setattr(module, "RETRY_BACKOFF", 0.0)
        monkeypatch.setattr(module, "DOWNLOAD_TIMEOUT", 5.0)
        monkeypatch.setattr(module, "CHUNK_SIZE", 512)
    return settings


def downloader(settings, headers=None, **kwargs: object) -> Downloader:
    return Downloader(settings.download, headers, **kwargs)


def test_download_file_writes_exact_bytes(server, settings, tmp_path: Path) -> None:
    server.state.add("/v/movie.mp4", PAYLOAD)
    dest = tmp_path / "out" / "movie.mp4"

    with downloader(settings) as dl:
        result = dl.download_file(server.url("/v/movie.mp4"), dest)

    assert dest.read_bytes() == PAYLOAD
    assert result.bytes_written == len(PAYLOAD)
    assert result.attempts == 1
    assert not (tmp_path / "out" / "movie.mp4.part").exists()


def test_download_file_replays_browser_headers(server, settings, tmp_path: Path) -> None:
    server.state.add("/v/a.mp4", PAYLOAD)
    headers = {
        "User-Agent": "Browser/1.0",
        "Referer": "https://site/watch",
        "Cookie": "sid=abc",
        "Range": "bytes=0-",
        "Host": "should-be-dropped",
    }

    with downloader(settings, headers) as dl:
        dl.download_file(server.url("/v/a.mp4"), tmp_path / "a.mp4")

    seen = server.state.requests_for("/v/a.mp4")[0]
    assert seen["user-agent"] == "Browser/1.0"
    assert seen["referer"] == "https://site/watch"
    assert seen["cookie"] == "sid=abc"
    assert seen["accept-encoding"] == "identity"
    assert "range" not in seen
    assert seen["host"] != "should-be-dropped"


def test_build_headers_fills_what_the_browser_did_not_send() -> None:
    fallback = build_headers({})
    assert fallback["User-Agent"].startswith("Mozilla/5.0")
    assert fallback["Accept-Encoding"] == "identity"


def test_resume_from_part_file(server, settings, tmp_path: Path) -> None:
    server.state.add("/v/big.mp4", PAYLOAD)
    dest = tmp_path / "big.mp4"
    part = dest.with_name("big.mp4.part")
    part.write_bytes(PAYLOAD[:1000])

    with downloader(settings) as dl:
        result = dl.download_file(server.url("/v/big.mp4"), dest)

    assert dest.read_bytes() == PAYLOAD
    assert result.resumed_bytes == 1000
    assert result.bytes_written == len(PAYLOAD)
    assert server.state.requests_for("/v/big.mp4")[0]["range"] == "bytes=1000-"


def test_206_with_wrong_start_restarts_instead_of_duplicating_bytes(
    settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    payload = bytes(range(200))
    url = "https://cdn.example/v/wrong-start.bin"
    dest = tmp_path / "wrong-start.bin"
    dest.with_name(dest.name + ".part").write_bytes(payload[:100])
    seen_ranges: list[str | None] = []

    with downloader(settings) as dl:

        def fake_open(_url: str, headers: dict[str, str]) -> httpx.Response:
            seen_ranges.append(headers.get("Range"))
            request = httpx.Request("GET", url)
            if headers.get("Range") == "bytes=100-":
                return httpx.Response(
                    206,
                    headers={"content-range": "bytes 0-99/200", "content-length": "100"},
                    content=payload[:100],
                    request=request,
                )
            return httpx.Response(200, headers={"content-length": "200"}, content=payload, request=request)

        monkeypatch.setattr(dl, "_open_stream", fake_open)
        result = dl.download_file(url, dest, expected_size=len(payload))

    assert dest.read_bytes() == payload
    assert result.bytes_written == len(payload)
    # The bad partial response was discarded and the object re-fetched whole.
    assert seen_ranges == ["bytes=100-", None]


def test_empty_206_does_not_report_partial_as_complete(
    settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    payload = bytes(range(200))
    url = "https://cdn.example/v/empty-206.bin"
    dest = tmp_path / "empty-206.bin"
    part = dest.with_name(dest.name + ".part")
    part.write_bytes(payload[:100])

    with downloader(settings) as dl:

        def fake_open(_url: str, _headers: dict[str, str]) -> httpx.Response:
            return httpx.Response(
                206,
                headers={"content-range": "bytes 100-199/200", "content-length": "0"},
                content=b"",
                request=httpx.Request("GET", url),
            )

        monkeypatch.setattr(dl, "_open_stream", fake_open)
        with pytest.raises(DownloadError):
            dl.download_file(url, dest)

    assert not dest.exists()
    assert part.read_bytes() == payload[:100]


def test_server_ignoring_range_restarts_cleanly(server, settings, tmp_path: Path) -> None:
    server.state.add("/v/c.mp4", PAYLOAD)
    server.state.ignore_range = True
    dest = tmp_path / "c.mp4"
    dest.with_name("c.mp4.part").write_bytes(PAYLOAD[:1000])

    with downloader(settings) as dl:
        result = dl.download_file(server.url("/v/c.mp4"), dest)

    assert dest.read_bytes() == PAYLOAD
    assert result.bytes_written == len(PAYLOAD)


@pytest.mark.parametrize(
    ("existing", "expected_requests"),
    [(PAYLOAD, 0), (b"broken", 1)],
)
def test_existing_file_handling(
    server, settings, tmp_path: Path, existing: bytes, expected_requests: int
) -> None:
    server.state.add("/v/existing.mp4", PAYLOAD)
    dest = tmp_path / "existing.mp4"
    dest.write_bytes(existing)

    with downloader(settings) as dl:
        result = dl.download_file(server.url("/v/existing.mp4"), dest, expected_size=len(PAYLOAD))

    assert result.already_complete is (expected_requests == 0)
    assert server.state.count("/v/existing.mp4") == expected_requests
    assert dest.read_bytes() == PAYLOAD


def test_empty_destination_is_not_treated_as_complete(server, settings, tmp_path: Path) -> None:
    server.state.add("/v/empty-dest.mp4", PAYLOAD)
    dest = tmp_path / "empty-dest.mp4"
    dest.write_bytes(b"")

    with downloader(settings) as dl:
        result = dl.download_file(server.url("/v/empty-dest.mp4"), dest)

    assert result.already_complete is False
    assert dest.read_bytes() == PAYLOAD
    assert server.state.count("/v/empty-dest.mp4") == 1


def test_oversized_part_file_is_discarded_before_resuming(server, settings, tmp_path: Path) -> None:
    server.state.add("/v/oversized-part.mp4", PAYLOAD)
    dest = tmp_path / "oversized-part.mp4"
    part = dest.with_name(dest.name + ".part")
    part.write_bytes(PAYLOAD + b"stale trailing bytes")

    with downloader(settings) as dl:
        result = dl.download_file(server.url("/v/oversized-part.mp4"), dest, expected_size=len(PAYLOAD))

    assert result.already_complete is False
    assert dest.read_bytes() == PAYLOAD
    assert "range" not in server.state.requests_for("/v/oversized-part.mp4")[0]


def test_retry_on_server_errors_then_succeed(server, settings, tmp_path: Path) -> None:
    server.state.add("/v/e.mp4", PAYLOAD)
    server.state.fail_next("/v/e.mp4", 2)

    with downloader(settings) as dl:
        result = dl.download_file(server.url("/v/e.mp4"), tmp_path / "e.mp4")

    assert result.attempts == 3
    assert server.state.count("/v/e.mp4") == 3
    assert (tmp_path / "e.mp4").read_bytes() == PAYLOAD


def test_retries_are_exhausted(server, settings, tmp_path: Path) -> None:
    server.state.add("/v/f.mp4", PAYLOAD)
    server.state.fail_next("/v/f.mp4", 99)
    settings.download.retries = 2

    with downloader(settings) as dl, pytest.raises(DownloadError) as info:
        dl.download_file(server.url("/v/f.mp4"), tmp_path / "f.mp4")

    assert info.value.attempts == 3
    assert "重试" in str(info.value)
    assert server.state.count("/v/f.mp4") == 3


def test_404_is_not_retried(server, settings, tmp_path: Path) -> None:
    with downloader(settings) as dl, pytest.raises(DownloadError) as info:
        dl.download_file(server.url("/v/missing.mp4"), tmp_path / "missing.mp4")

    assert info.value.status == 404
    assert server.state.count("/v/missing.mp4") == 1


def test_403_is_retried_once(server, settings, tmp_path: Path) -> None:
    server.state.add("/v/denied.mp4", PAYLOAD)
    server.state.fail_next("/v/denied.mp4", 1, status=403)

    with downloader(settings) as dl:
        result = dl.download_file(server.url("/v/denied.mp4"), tmp_path / "denied.mp4")

    assert result.attempts == 2
    assert server.state.count("/v/denied.mp4") == 2
    assert (tmp_path / "denied.mp4").read_bytes() == PAYLOAD


def test_403_still_fails_after_the_retry_budget(server, settings, tmp_path: Path) -> None:
    server.state.add("/v/locked.mp4", PAYLOAD)
    server.state.fail_next("/v/locked.mp4", 99, status=403)

    with downloader(settings) as dl, pytest.raises(DownloadError) as info:
        dl.download_file(server.url("/v/locked.mp4"), tmp_path / "locked.mp4")

    assert info.value.status == 403
    # One retry per downloader, then give up instead of hammering a dead token.
    assert server.state.count("/v/locked.mp4") == 2


def test_pacing_engages_after_a_burst_of_403(settings) -> None:
    from vcatcher.download.client import (
        _SLOW_AFTER_FORBIDDEN,
        _SLOW_GAP,
        _SLOW_RECOVER_AFTER,
    )

    with downloader(settings) as dl:
        for _ in range(_SLOW_AFTER_FORBIDDEN):
            dl._note_forbidden()
        assert dl._slow is True

        start = time.monotonic()
        dl._pace()
        dl._pace()
        dl._pace()
        assert time.monotonic() - start >= 1.5 * _SLOW_GAP

        for _ in range(_SLOW_RECOVER_AFTER):
            dl._note_success()
        assert dl._slow is False
        start = time.monotonic()
        dl._pace()
        assert time.monotonic() - start < _SLOW_GAP / 2


def test_truncated_body_resumes_on_retry(server, settings, tmp_path: Path) -> None:
    server.state.add("/v/g.mp4", PAYLOAD)
    server.state.truncate_next("/v/g.mp4", 1500)

    with downloader(settings) as dl:
        result = dl.download_file(server.url("/v/g.mp4"), tmp_path / "g.mp4")

    assert result.attempts >= 2
    assert (tmp_path / "g.mp4").read_bytes() == PAYLOAD

    requests = server.state.requests_for("/v/g.mp4")
    assert "range" not in requests[0]
    assert requests[-1]["range"].startswith("bytes=")
    # Resume from what actually reached disk.
    offset = int(requests[-1]["range"][len("bytes=") : -1])
    assert 0 < offset <= 1500
    assert result.resumed_bytes == offset


def test_truncated_body_smaller_than_chunk_keeps_partial_bytes(server, settings, tmp_path: Path) -> None:
    """A drop before the stream read size must not discard already-sent bytes."""
    server.state.add("/v/g-small.mp4", PAYLOAD)
    server.state.truncate_next("/v/g-small.mp4", 300)
    dest = tmp_path / "g-small.mp4"

    with downloader(settings) as dl:
        result = dl.download_file(server.url("/v/g-small.mp4"), dest)

    assert dest.read_bytes() == PAYLOAD
    assert result.resumed_bytes == 300
    requests = server.state.requests_for("/v/g-small.mp4")
    assert "range" not in requests[0]
    assert requests[1]["range"] == "bytes=300-"


def test_progress_on_each_retry_does_not_exhaust_retry_budget(server, settings, tmp_path: Path) -> None:
    """Repeated truncation may need more requests than ``retries`` when each advances."""
    server.state.add("/v/g-progress.mp4", PAYLOAD)
    for _ in range(3):
        server.state.truncate_next("/v/g-progress.mp4", 300)
    settings.download.retries = 1
    dest = tmp_path / "g-progress.mp4"

    with downloader(settings) as dl:
        result = dl.download_file(server.url("/v/g-progress.mp4"), dest)

    assert dest.read_bytes() == PAYLOAD
    assert result.attempts >= 4
    ranges = [item.get("range") for item in server.state.requests_for("/v/g-progress.mp4")]
    assert ranges == [None, "bytes=300-", "bytes=600-", "bytes=900-"]


@pytest.mark.parametrize("compressed", [False, True])
def test_png_wrapped_response_is_unwrapped(server, settings, tmp_path: Path, *, compressed: bool) -> None:
    path = "/v/wrapped.png"
    payload = b"\x47" + PAYLOAD[1:]
    server.state.add(path, png_wrapped(payload, compressed=compressed))
    server.state.content_types[path] = "image/png"
    dest = tmp_path / "wrapped.ts"

    with downloader(settings) as dl:
        result = dl.download_file(server.url(path), dest)

    assert dest.read_bytes() == payload
    assert result.bytes_written == len(payload)


def test_manifest_fetcher_decodes_png_wrapped_playlist(server) -> None:
    from vcatcher.capture.detector import ManifestFetcher

    path = "/api/hls/video-id"
    playlist = "#EXTM3U\n#EXT-X-ENDLIST\n"
    server.state.add(path, png_wrapped(playlist.encode(), compressed=True))
    server.state.content_types[path] = "image/png"

    assert ManifestFetcher(timeout=5.0).fetch(server.url(path), {}) == playlist


def test_unexpected_worker_error_fails_segment_batch(
    server, settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    segment = Segment(idx=0, url=server.url("/v/worker-crash.ts"))

    def crash(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("unexpected boom")

    monkeypatch.setattr(Downloader, "_fetch_segment", crash)
    with downloader(settings) as dl:
        result = dl.download_segments([segment], tmp_path / "segments")

    assert result.ok is False
    assert result.failed == 1
    assert result.completed == 0
    assert "RuntimeError" in result.errors[0] and "unexpected boom" in result.errors[0]


def test_byte_range_segment_download(server, settings, tmp_path: Path) -> None:
    server.state.add("/v/h.mp4", PAYLOAD)
    dest = tmp_path / "slice.bin"

    with downloader(settings) as dl:
        result = dl.download_file(server.url("/v/h.mp4"), dest, byte_range=(1000, 1999))

    assert dest.read_bytes() == PAYLOAD[1000:2000]
    assert result.bytes_written == 1000
    assert server.state.requests_for("/v/h.mp4")[0]["range"] == "bytes=1000-1999"


def test_byte_range_without_server_range_support(server, settings, tmp_path: Path) -> None:
    server.state.add("/v/i.mp4", PAYLOAD)
    server.state.ignore_range = True
    dest = tmp_path / "slice2.bin"

    with downloader(settings) as dl:
        dl.download_file(server.url("/v/i.mp4"), dest, byte_range=(1000, 1999))

    assert dest.read_bytes() == PAYLOAD[1000:2000]


def test_byte_range_partial_file_restarts_when_server_ignores_range(server, settings, tmp_path: Path) -> None:
    server.state.add("/v/i2.mp4", PAYLOAD)
    server.state.ignore_range = True
    dest = tmp_path / "slice3.bin"
    dest.with_name("slice3.bin.part").write_bytes(PAYLOAD[1000:1100])

    with downloader(settings) as dl:
        result = dl.download_file(server.url("/v/i2.mp4"), dest, byte_range=(1000, 1999))

    assert dest.read_bytes() == PAYLOAD[1000:2000]
    assert result.bytes_written == 1000


def test_progress_callback_reports_bytes(server, settings, tmp_path: Path) -> None:
    server.state.add("/v/j.mp4", PAYLOAD)
    events: list[ProgressEvent] = []

    with downloader(settings, on_progress=events.append) as dl:
        dl.download_file(server.url("/v/j.mp4"), tmp_path / "j.mp4", expected_size=len(PAYLOAD))

    assert events
    assert events[-1].bytes_done == len(PAYLOAD)
    assert events[-1].bytes_total == len(PAYLOAD)
    assert events[-1].percent == 100.0


def test_progress_uses_content_length_without_expected_size(server, settings, tmp_path: Path) -> None:
    server.state.add("/v/k.mp4", PAYLOAD)
    events: list[ProgressEvent] = []

    with downloader(settings, on_progress=events.append) as dl:
        dl.download_file(server.url("/v/k.mp4"), tmp_path / "k.mp4")

    assert events
    assert events[-1].bytes_total == len(PAYLOAD)
    assert events[-1].percent == 100.0


def test_download_segments_parallel_then_resume_skips(server, settings, tmp_path: Path) -> None:
    segments = []
    for idx in range(5):
        path = f"/seg/{idx}.ts"
        server.state.add(path, bytes([idx]) * 2048)
        segments.append(Segment(idx=idx, url=server.url(path), duration=4.0))

    out = tmp_path / "segments"
    with downloader(settings) as dl:
        first = dl.download_segments(segments, out, workers=3)

    assert first.ok
    assert first.completed == 5
    assert first.skipped == 0
    assert first.bytes_written == 5 * 2048
    assert [p.name for p in first.files] == [f"{i:05d}.ts" for i in range(5)]
    assert (out / "00003.ts").read_bytes() == bytes([3]) * 2048

    before = len(server.state.requests)
    with downloader(settings) as dl:
        second = dl.download_segments(segments, out, workers=3)

    assert second.skipped == 5
    assert second.completed == 0
    assert len(server.state.requests) == before  # nothing refetched


def test_download_segments_reports_failure(server, settings, tmp_path: Path) -> None:
    server.state.add("/ok/0.ts", b"a" * 64)
    segments = [
        Segment(idx=0, url=server.url("/ok/0.ts")),
        Segment(idx=1, url=server.url("/missing/1.ts")),
    ]

    with downloader(settings) as dl:
        result = dl.download_segments(segments, tmp_path / "mix", workers=2)

    assert result.ok is False
    assert result.failed == 1
    assert result.completed == 1
    assert any("#1" in error for error in result.errors)


def test_download_segments_with_init_and_range(server, settings, tmp_path: Path) -> None:
    server.state.add("/m/init.mp4", PAYLOAD[:128])
    server.state.add("/m/media.mp4", PAYLOAD)
    init = Segment(idx=-1, url=server.url("/m/init.mp4"))
    segments = [
        Segment(idx=0, url=server.url("/m/media.mp4"), byte_range=(0, 999)),
        Segment(idx=1, url=server.url("/m/media.mp4"), byte_range=(1000, 1999)),
    ]

    with downloader(settings) as dl:
        result = dl.download_segments(segments, tmp_path / "m", init=init, workers=2)

    assert result.ok
    assert [p.name for p in result.files] == ["init.mp4", "00000.mp4", "00001.mp4"]
    assert (tmp_path / "m" / "init.mp4").read_bytes() == PAYLOAD[:128]
    assert (tmp_path / "m" / "00000.mp4").read_bytes() == PAYLOAD[0:1000]
    assert (tmp_path / "m" / "00001.mp4").read_bytes() == PAYLOAD[1000:2000]


def test_download_segments_init_failure_stops_early(server, settings, tmp_path: Path) -> None:
    segments = [Segment(idx=0, url=server.url("/none/0.ts"))]
    init = Segment(idx=-1, url=server.url("/none/init.mp4"))

    with downloader(settings) as dl:
        result = dl.download_segments(segments, tmp_path / "n", init=init)

    assert result.ok is False
    assert result.failed == 1
    assert "init" in result.errors[0]


# ---- rate limiting -------------------------------------------------------
def test_limiter_paces_to_the_configured_rate(monkeypatch: pytest.MonkeyPatch) -> None:
    sleeps: list[float] = []
    clock = {"now": 1000.0}

    monkeypatch.setattr("vcatcher.download.limiter.time.monotonic", lambda: clock["now"])

    def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        clock["now"] += seconds

    monkeypatch.setattr("vcatcher.download.limiter.time.sleep", fake_sleep)

    unlimited = RateLimiter(0)
    unlimited.acquire(10 * 1024 * 1024)
    assert unlimited.enabled is False and sleeps == []

    limiter = RateLimiter(16)  # 16 KiB/s
    for _ in range(8):
        limiter.acquire(4 * 1024)  # 4 KiB at a time -> 32 KiB total

    # 32 KiB at 16 KiB/s takes 2s of waiting, whatever the chunking.
    assert sum(sleeps) == pytest.approx(2.0, abs=0.05)
    assert clock["now"] - 1000.0 == pytest.approx(2.0, abs=0.05)
    assert limiter.total_requested == 32 * 1024


def test_replace_retries_a_transient_windows_lock(tmp_path: Path, monkeypatch) -> None:
    source = tmp_path / "a.ts.enc.part"
    source.write_bytes(b"x")
    target = tmp_path / "a.ts.enc"
    real_replace = Path.replace
    calls: list[Path] = []

    def flaky(self: Path, dst: Path) -> None:
        calls.append(self)
        if len(calls) < 3:  # antivirus/indexer has the file open for a moment
            raise PermissionError(32, "另一个程序正在使用此文件，进程无法访问。")
        real_replace(self, dst)

    monkeypatch.setattr(Path, "replace", flaky)
    fsutil.replace_with_retry(source, target, delay=0)

    assert target.read_bytes() == b"x"
    assert len(calls) == 3
    assert not source.exists()


def test_replace_gives_up_when_the_file_stays_locked(tmp_path: Path, monkeypatch) -> None:
    source = tmp_path / "b.part"
    source.write_bytes(b"x")

    def always_locked(_self: Path, _dst: Path) -> None:
        raise PermissionError(32, "另一个程序正在使用此文件，进程无法访问。")

    monkeypatch.setattr(Path, "replace", always_locked)
    with pytest.raises(PermissionError):
        fsutil.replace_with_retry(source, tmp_path / "b.ts", retries=2, delay=0)


def test_unlink_retries_a_transient_lock(tmp_path: Path, monkeypatch) -> None:
    victim = tmp_path / "c.part"
    victim.write_bytes(b"1")
    real_unlink = Path.unlink
    calls: list[int] = []

    def flaky(self, *args: object, **kwargs: object):
        calls.append(1)
        if len(calls) < 2:
            raise PermissionError(32, "busy")
        return real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", flaky)
    fsutil.unlink_with_retry(victim, delay=0)
    assert not victim.exists()


def _payload(length: int) -> bytes:
    return bytes(index % 256 for index in range(length))


def _encrypt(payload: bytes, key: bytes, iv: bytes) -> bytes:
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    padding = 16 - len(payload) % 16
    encryptor = Cipher(algorithms.AES(key), modes.CBC(iv)).encryptor()
    return encryptor.update(payload + bytes([padding]) * padding) + encryptor.finalize()


def test_a_complete_part_file_is_renamed_without_a_416(server, settings, tmp_path: Path) -> None:
    server.state.add("/v/c.ts", PAYLOAD)
    dest = tmp_path / "c.ts"
    # A run that died between writing the part and renaming it leaves this.
    dest.with_name("c.ts.part").write_bytes(PAYLOAD)

    with Downloader(settings.download) as dl:
        result = dl.download_file(server.url("/v/c.ts"), dest)

    assert dest.read_bytes() == PAYLOAD
    assert result.already_complete is False
    assert server.state.requests_for("/v/c.ts")  # asked once, answered 416


def test_an_oversized_part_file_restarts_from_zero(server, settings, tmp_path: Path) -> None:
    server.state.add("/v/d.ts", PAYLOAD)
    dest = tmp_path / "d.ts"
    dest.with_name("d.ts.part").write_bytes(PAYLOAD + b"stale-tail")

    with Downloader(settings.download) as dl:
        dl.download_file(server.url("/v/d.ts"), dest)

    assert dest.read_bytes() == PAYLOAD


def test_a_locked_segment_does_not_abort_the_rest(server, settings, tmp_path: Path, monkeypatch) -> None:
    segments = []
    for index in range(3):
        server.state.add(f"/v/s{index}.ts", PAYLOAD)
        segments.append(Segment(idx=index, url=server.url(f"/v/s{index}.ts")))

    real = Downloader.download_file

    def flaky(self, url, dest, **kwargs: object):
        if url.endswith("s1.ts"):
            raise PermissionError(32, "另一个程序正在使用此文件，进程无法访问。")
        return real(self, url, dest, **kwargs)

    monkeypatch.setattr(Downloader, "download_file", flaky)
    with Downloader(settings.download) as dl:
        result = dl.download_segments(segments, tmp_path / "video")

    assert result.failed == 1 and result.completed == 2
    assert not result.ok
    assert "写入文件失败" in result.errors[0]
    assert len(list((tmp_path / "video").glob("*.ts"))) == 2


def test_aes128_roundtrip_and_iv_handling() -> None:
    key = bytes(range(16))
    iv = bytes(range(16, 32))
    payload = b"\x47" + (_payload(188 * 4))  # looks like a TS packet
    ciphertext = _encrypt(payload, key, iv)

    assert not _looks_plaintext(ciphertext)
    assert _decrypt_bytes(ciphertext, key, iv) == payload

    # Explicit IV wins; without one the media sequence number becomes the IV.
    assert parse_iv("0x" + iv.hex(), 99) == iv
    assert parse_iv(iv.hex().upper(), None) == iv
    assert parse_iv(None, 7) == (7).to_bytes(16, "big")
    assert parse_iv(None, None) is None

    # A wrong key cannot be silently accepted: padding and header both fail.
    with pytest.raises(DecryptError):
        _decrypt_bytes(ciphertext, bytes(16), iv)
    # A wrong IV keeps the padding intact but corrupts the first block; the
    # container check must still reject it instead of returning garbage.
    wrong_iv = bytes([iv[0] ^ 1]) + iv[1:]
    with pytest.raises(DecryptError):
        _decrypt_bytes(ciphertext, key, wrong_iv)


def test_aes128_segment_download_decrypts_in_place(server, settings, tmp_path: Path) -> None:
    key = bytes(range(16))
    iv = bytes(range(16, 32))
    plain = b"\x47" + (_payload(188 * 8))
    ciphertext = _encrypt(plain, key, iv)
    server.state.add("/enc/key.bin", key)
    server.state.add("/enc/0.ts", ciphertext)

    segment = Segment(
        idx=0,
        url=server.url("/enc/0.ts"),
        key_uri=server.url("/enc/key.bin"),
        iv="0x" + iv.hex(),
    )
    with Downloader(settings.download) as downloader:
        result = downloader.download_segments([segment], tmp_path / "enc", decrypt=True)

    assert result.ok and result.decrypted == 1
    assert (tmp_path / "enc" / "00000.ts").read_bytes() == plain
    assert not list((tmp_path / "enc").glob("*.enc"))
    assert server.state.count("/enc/key.bin") == 1

    # Running again skips the already-decrypted file instead of re-downloading.
    with Downloader(settings.download) as downloader:
        again = downloader.download_segments([segment], tmp_path / "enc", decrypt=True)
    assert again.skipped == 1 and again.decrypted == 0


def test_progress_tracker_emits_between_segments() -> None:
    """A slow segment must not freeze the bar: the tracker ticks on its own."""
    from vcatcher.download.progress import ProgressTracker

    events: list[ProgressEvent] = []
    tracker = ProgressTracker(total=10, callback=events.append, tick=0.02)
    tracker.start()
    time.sleep(0.12)
    tracker.close()

    assert len(events) >= 2
    settled = len(events)
    time.sleep(0.08)
    assert len(events) == settled


# ---- PNG(roUd) wrapping, ranges and resource limits -----------------------


def _stream_response(status: int, headers: dict[str, str], body: bytes, url: str) -> httpx.Response:
    """Build an httpx response that streams ``body`` without adding Content-Length."""
    return httpx.Response(
        status,
        headers=headers,
        stream=httpx.ByteStream(body),
        request=httpx.Request("GET", url),
    )


def test_unwrap_png_rejects_oversized_encoded_and_decoded_bodies(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from vcatcher.media import wrapped as wrapped_module
    from vcatcher.media.wrapped import WrappedPngTooLargeError, unwrap_png

    payload = b"payload-" * 1024
    encoded = png_wrapped(payload, compressed=True)
    assert unwrap_png(encoded) == payload
    assert unwrap_png(encoded, max_encoded_bytes=len(encoded), max_decoded_bytes=len(payload)) == payload

    with pytest.raises(WrappedPngTooLargeError):
        unwrap_png(encoded, max_encoded_bytes=len(encoded) - 1)
    with pytest.raises(WrappedPngTooLargeError):
        unwrap_png(encoded, max_decoded_bytes=len(payload) - 1)

    monkeypatch.setattr(wrapped_module, "DEFAULT_MAX_DECODED_BYTES", len(payload) - 1)
    with pytest.raises(WrappedPngTooLargeError):
        unwrap_png(encoded)


def test_iter_unwrap_png_streams_in_chunks_and_enforces_limits() -> None:
    from vcatcher.media.wrapped import WrappedPngError, WrappedPngTooLargeError, iter_unwrap_png

    payload = b"\x47" + _payload(4096)
    encoded = png_wrapped(payload, compressed=True)
    chunks = [encoded[index : index + 7] for index in range(0, len(encoded), 7)]

    assert b"".join(iter_unwrap_png(chunks)) == payload
    with pytest.raises(WrappedPngTooLargeError):
        b"".join(iter_unwrap_png(chunks, max_decoded_bytes=len(payload) - 1))
    with pytest.raises(WrappedPngTooLargeError):
        b"".join(iter_unwrap_png(chunks, max_encoded_bytes=len(encoded) - 1))
    with pytest.raises(WrappedPngError):
        b"".join(iter_unwrap_png([b"\x89PNG\r\n\x1a\nnot really a png"]))
    with pytest.raises(WrappedPngError):
        b"".join(iter_unwrap_png([b"not a png"]))


@pytest.mark.parametrize(
    ("limit_name", "compressed", "limit"),
    [
        ("DEFAULT_MAX_DECODED_BYTES", True, 1024),
        ("DEFAULT_MAX_ENCODED_BYTES", False, -1),
    ],
)
def test_png_wrapped_download_uses_default_limits_and_reports_explicit_error(  # noqa: PLR0913, PLR0917
    server,
    settings,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    limit_name: str,
    compressed: bool,
    limit: int,
) -> None:
    from vcatcher.media import wrapped as wrapped_module

    payload = b"\x47" + _payload(100_000)
    encoded = png_wrapped(payload, compressed=compressed)
    monkeypatch.setattr(wrapped_module, limit_name, len(encoded) - 1 if limit < 0 else limit)
    path = "/v/too-big.png"
    server.state.add(path, encoded)
    server.state.content_types[path] = "image/png"
    dest = tmp_path / "too-big.ts"

    with downloader(settings) as dl, pytest.raises(DownloadError) as info:
        dl.download_file(server.url(path), dest)

    assert "上限" in str(info.value)
    assert not dest.exists()
    assert server.state.count(path) == 1


@pytest.mark.parametrize("compressed", [False, True])
def test_png_wrapped_byte_range_uses_plaintext_offsets_when_range_is_honored(
    server, settings, tmp_path: Path, *, compressed: bool
) -> None:
    plain = b"\x47" + PAYLOAD[1:]
    path = "/v/wrapped-range.png"
    server.state.add(path, png_wrapped(plain, compressed=compressed))
    server.state.content_types[path] = "image/png"
    dest = tmp_path / "wrapped-range.ts"

    with downloader(settings) as dl:
        result = dl.download_file(server.url(path), dest, byte_range=(1000, 1999))

    assert dest.read_bytes() == plain[1000:2000]
    assert result.bytes_written == 1000
    requests = server.state.requests_for(path)
    assert [item.get("range") for item in requests] == ["bytes=1000-1999", None]
    assert not dest.with_name(dest.name + ".part").exists()


@pytest.mark.parametrize("compressed", [False, True])
def test_png_wrapped_byte_range_slices_decoded_payload_when_range_is_ignored(
    server, settings, tmp_path: Path, *, compressed: bool
) -> None:
    plain = b"\x47" + PAYLOAD[1:]
    path = "/v/wrapped-ignored-range.png"
    server.state.add(path, png_wrapped(plain, compressed=compressed))
    server.state.content_types[path] = "image/png"
    server.state.ignore_range = True
    dest = tmp_path / "wrapped-ignored-range.ts"

    with downloader(settings) as dl:
        result = dl.download_file(server.url(path), dest, byte_range=(1000, 1999))

    assert dest.read_bytes() == plain[1000:2000]
    assert result.bytes_written == 1000
    requests = server.state.requests_for(path)
    assert len(requests) == 1
    assert requests[0]["range"] == "bytes=1000-1999"


@pytest.mark.parametrize("compressed", [False, True])
def test_png_wrapped_init_and_segment_byte_ranges(
    server, settings, tmp_path: Path, *, compressed: bool
) -> None:
    plain = b"\x47" + _payload(4096)
    path = "/m/wrapped-media.mp4"
    server.state.add(path, png_wrapped(plain, compressed=compressed))
    server.state.content_types[path] = "image/png"
    init = Segment(idx=-1, url=server.url(path), byte_range=(0, 127))
    segments = [Segment(idx=0, url=server.url(path), byte_range=(128, 1151))]
    out = tmp_path / "wrapped-m"

    with downloader(settings) as dl:
        result = dl.download_segments(segments, out, init=init)

    assert result.ok
    assert result.files == [out / "init.mp4", out / "00000.mp4"]
    assert (out / "init.mp4").read_bytes() == plain[:128]
    assert (out / "00000.mp4").read_bytes() == plain[128:1152]


@pytest.mark.parametrize("compressed", [False, True])
@pytest.mark.parametrize("content_type", ["application/octet-stream", "video/mp2t"])
def test_png_wrapped_wrong_content_type_is_detected_by_signature(
    server, settings, tmp_path: Path, *, compressed: bool, content_type: str
) -> None:
    plain = b"\x47" + PAYLOAD[1:]
    path = "/v/mislabeled.bin"
    server.state.add(path, png_wrapped(plain, compressed=compressed))
    server.state.content_types[path] = content_type
    dest = tmp_path / "mislabeled.ts"

    with downloader(settings) as dl:
        result = dl.download_file(server.url(path), dest)

    assert dest.read_bytes() == plain
    assert result.bytes_written == len(plain)
    assert server.state.count(path) == 1


@pytest.mark.parametrize("compressed", [False, True])
def test_png_wrapped_wrong_content_type_with_range_from_zero(
    server, settings, tmp_path: Path, *, compressed: bool
) -> None:
    plain = b"\x47" + PAYLOAD[1:]
    path = "/v/mislabeled-ranged.bin"
    server.state.add(path, png_wrapped(plain, compressed=compressed))
    server.state.content_types[path] = "application/octet-stream"
    dest = tmp_path / "mislabeled-ranged.ts"

    with downloader(settings) as dl:
        result = dl.download_file(server.url(path), dest, byte_range=(0, 999))

    assert dest.read_bytes() == plain[:1000]
    assert result.bytes_written == 1000
    requests = server.state.requests_for(path)
    assert [item.get("range") for item in requests] == ["bytes=0-999", None]


def test_png_wrapped_wrong_content_type_later_ranges_remember_the_url(
    server, settings, tmp_path: Path
) -> None:
    plain = b"\x47" + _payload(2048)
    path = "/v/mislabeled-shared.bin"
    server.state.add(path, png_wrapped(plain, compressed=True))
    server.state.content_types[path] = "application/octet-stream"
    segments = [
        Segment(idx=0, url=server.url(path), byte_range=(0, 1023)),
        Segment(idx=1, url=server.url(path), byte_range=(1024, 2047)),
    ]
    out = tmp_path / "shared-wrapped"

    with downloader(settings) as dl:
        result = dl.download_segments(segments, out, workers=1)

    assert result.ok
    assert (out / "00000.bin").read_bytes() == plain[:1024]
    assert (out / "00001.bin").read_bytes() == plain[1024:2048]
    requests = server.state.requests_for(path)
    # The first range probes with Range, detects PNG magic, then refetches whole.
    # The second range already knows the URL is wrapped and skips Range entirely.
    assert [item.get("range") for item in requests] == ["bytes=0-1023", None, None]


def test_png_wrapped_persistent_206_fails_without_endless_refetch(
    settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plain = b"\x47" + PAYLOAD[1:]
    encoded = png_wrapped(plain)
    url = "https://cdn.example/v/always-partial.png"
    dest = tmp_path / "always-partial.ts"
    seen_ranges: list[str | None] = []

    with downloader(settings) as dl:

        def fake_open(_url: str, headers: dict[str, str]) -> httpx.Response:
            seen_ranges.append(headers.get("Range"))
            return httpx.Response(
                206,
                headers={
                    "content-type": "image/png",
                    "content-range": f"bytes 0-{len(encoded) - 1}/{len(encoded)}",
                },
                content=encoded,
                request=httpx.Request("GET", url),
            )

        monkeypatch.setattr(dl, "_open_stream", fake_open)
        with pytest.raises(DownloadError) as info:
            dl.download_file(url, dest)

    assert seen_ranges == [None, None]
    assert "PNG" in str(info.value)
    assert not dest.exists()


def test_png_wrapped_wrong_content_type_resume_restarts_whole(
    settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plain = b"\x47" + PAYLOAD[1:]
    encoded = png_wrapped(plain)
    url = "https://cdn.example/v/mislabeled-resume.bin"
    dest = tmp_path / "mislabeled-resume.ts"
    calls: list[str | None] = []

    class _CutStream(httpx.SyncByteStream):
        def __iter__(self) -> Iterator[bytes]:
            yield encoded[: 17 + 100]
            raise httpx.ReadError("cut", request=httpx.Request("GET", url))

    with downloader(settings) as dl:

        def fake_open(_url: str, headers: dict[str, str]) -> httpx.Response:
            calls.append(headers.get("Range"))
            if len(calls) == 1:
                return httpx.Response(
                    200,
                    headers={"content-type": "application/octet-stream"},
                    stream=_CutStream(),
                    request=httpx.Request("GET", url),
                )
            return httpx.Response(
                200,
                headers={"content-type": "application/octet-stream"},
                content=encoded,
                request=httpx.Request("GET", url),
            )

        monkeypatch.setattr(dl, "_open_stream", fake_open)
        result = dl.download_file(url, dest)

    assert dest.read_bytes() == plain
    assert result.bytes_written == len(plain)
    assert result.attempts == 2
    assert calls == [None, None]


# ---- AES-128 resume, method dispatch and key-retry behaviour --------------


@pytest.mark.parametrize("stale_kind", ["ciphertext", "partial", "foreign"])
def test_aes128_byte_range_does_not_skip_stale_or_partial_file(
    server, settings, tmp_path: Path, *, stale_kind: str
) -> None:
    key = bytes(range(16))
    iv = bytes(range(16, 32))
    plain = b"\x47" + _payload(188 * 8)
    ciphertext = _encrypt(plain, key, iv)
    path = f"/enc-stale/{stale_kind}.ts"
    key_path = "/enc-stale/key.bin"
    server.state.add(path, ciphertext)
    server.state.add(key_path, key)
    segment = Segment(
        idx=0,
        url=server.url(path),
        byte_range=(0, len(ciphertext) - 1),
        key_uri=server.url(key_path),
        iv="0x" + iv.hex(),
        extra={"encryption": "AES-128"},
    )
    out = tmp_path / f"enc-stale-{stale_kind}"
    out.mkdir()
    target = out / "00000.ts"
    if stale_kind == "ciphertext":
        target.write_bytes(ciphertext)
    elif stale_kind == "partial":
        target.write_bytes(plain[: len(plain) // 2])
    else:
        target.write_bytes(b"not-a-media-container" * ((len(plain) // 22) + 1))

    with Downloader(settings.download) as dl:
        result = dl.download_segments([segment], out, decrypt=True)

    assert result.ok and result.decrypted == 1
    assert target.read_bytes() == plain
    assert server.state.count(key_path) == 1


def test_aes128_byte_range_skips_existing_plaintext_without_key_or_cipher_requests(
    server, settings, tmp_path: Path
) -> None:
    key = bytes(range(16))
    iv = bytes(range(16, 32))
    plain = b"\x47" + _payload(188 * 8)
    ciphertext = _encrypt(plain, key, iv)
    path = "/enc-skip-range/0.ts"
    key_path = "/enc-skip-range/key.bin"
    server.state.add(path, ciphertext)
    server.state.add(key_path, key)
    segment = Segment(
        idx=0,
        url=server.url(path),
        byte_range=(0, len(ciphertext) - 1),
        key_uri=server.url(key_path),
        iv="0x" + iv.hex(),
        extra={"encryption": "AES-128"},
    )
    out = tmp_path / "enc-skip-range"
    out.mkdir()
    (out / "00000.ts").write_bytes(plain)

    with Downloader(settings.download) as dl:
        result = dl.download_segments([segment], out, decrypt=True)

    assert result.ok and result.skipped == 1
    assert result.decrypted == 0 and result.completed == 0
    assert server.state.count(path) == 0
    assert server.state.count(key_path) == 0


def test_aes128_byte_range_rerun_skips_plaintext_without_network(server, settings, tmp_path: Path) -> None:
    key = bytes(range(16))
    iv = bytes(range(16, 32))
    plain = b"\x47" + _payload(188 * 8)
    ciphertext = _encrypt(plain, key, iv)
    path = "/enc-rerun/0.ts"
    key_path = "/enc-rerun/key.bin"
    server.state.add(path, ciphertext)
    server.state.add(key_path, key)
    segment = Segment(
        idx=0,
        url=server.url(path),
        byte_range=(0, len(ciphertext) - 1),
        key_uri=server.url(key_path),
        iv="0x" + iv.hex(),
        extra={"encryption": "AES-128"},
    )
    out = tmp_path / "enc-rerun"

    with Downloader(settings.download) as dl:
        first = dl.download_segments([segment], out, decrypt=True)
    assert first.ok and first.decrypted == 1
    assert (out / "00000.ts").read_bytes() == plain
    requests_before = len(server.state.requests)

    with Downloader(settings.download) as dl:
        again = dl.download_segments([segment], out, decrypt=True)

    assert again.ok and again.skipped == 1
    assert again.decrypted == 0 and again.completed == 0
    assert len(server.state.requests) == requests_before


def test_sample_aes_segment_is_not_sent_to_cbc_or_rejected_as_drm(server, settings, tmp_path: Path) -> None:
    raw = b"\x47" + _payload(4096)
    key = bytes(range(16))
    path = "/sample-aes/0.ts"
    key_path = "/sample-aes/key.bin"
    server.state.add(path, raw)
    server.state.add(key_path, key)
    segment = Segment(
        idx=0,
        url=server.url(path),
        key_uri=server.url(key_path),
        iv="0x" + "00" * 16,
        extra={"encryption": "SAMPLE-AES", "drm": True},
    )
    out = tmp_path / "sample-aes"

    with Downloader(settings.download) as dl:
        assert dl._key_ring([segment], True) is None
        result = dl.download_segments([segment], out, decrypt=True)

    assert result.ok and result.completed == 1 and result.decrypted == 0
    assert (out / "00000.ts").read_bytes() == raw
    assert server.state.count(key_path) == 0


@pytest.mark.parametrize("status", [408, 425, 429, 500, 503, 599])
def test_key_fetch_retries_retryable_status_then_succeeds(server, settings, status: int) -> None:
    key = bytes(range(16))
    path = f"/key/retry-{status}.bin"
    server.state.add(path, key)
    server.state.fail_next(path, 2, status=status)

    with downloader(settings) as dl:
        assert dl._fetch_bytes(server.url(path)) == key

    assert server.state.count(path) == 3


@pytest.mark.parametrize("error_kind", ["connect", "timeout"])
def test_key_fetch_retries_transport_errors_then_succeeds(
    server, settings, monkeypatch: pytest.MonkeyPatch, *, error_kind: str
) -> None:
    key = bytes(range(16))
    path = f"/key/transport-{error_kind}.bin"
    server.state.add(path, key)
    real_get = httpx.Client.get
    calls = {"count": 0}

    def flaky_get(self: httpx.Client, url: str, *args: object, **kwargs: object) -> httpx.Response:
        calls["count"] += 1
        if calls["count"] <= 2:
            request = httpx.Request("GET", url)
            if error_kind == "connect":
                raise httpx.ConnectError("boom", request=request)
            raise httpx.ReadTimeout("slow", request=request)
        return real_get(self, url, *args, **kwargs)

    monkeypatch.setattr(httpx.Client, "get", flaky_get)
    with downloader(settings) as dl:
        assert dl._fetch_bytes(server.url(path)) == key

    assert calls["count"] == 3
    assert server.state.count(path) == 1


def test_key_fetch_uses_exponential_backoff(server, settings, monkeypatch: pytest.MonkeyPatch) -> None:
    key = bytes(range(16))
    path = "/key/backoff.bin"
    server.state.add(path, key)
    server.state.fail_next(path, 2, status=503)
    delays: list[float] = []
    monkeypatch.setattr(client_module, "RETRY_BACKOFF", 0.75)
    monkeypatch.setattr(client_module.time, "sleep", delays.append)

    with downloader(settings) as dl:
        assert dl._fetch_bytes(server.url(path)) == key

    assert delays == pytest.approx([0.75, 1.5])
    assert server.state.count(path) == 3


def test_key_fetch_exhaustion_is_decrypt_error_with_status(server, settings) -> None:
    key = bytes(range(16))
    path = "/key/down.bin"
    server.state.add(path, key)
    server.state.fail_next(path, 99, status=503)
    settings.download.retries = 2

    with downloader(settings) as dl, pytest.raises(DecryptError) as info:
        dl._fetch_bytes(server.url(path))

    assert info.value.status == 503
    assert "503" in str(info.value)
    assert server.state.count(path) == 3


def test_aes128_parallel_segments_share_retried_key(server, settings, tmp_path: Path) -> None:
    key = bytes(range(16))
    iv = bytes(range(16, 32))
    plain = b"\x47" + _payload(188 * 8)
    ciphertext = _encrypt(plain, key, iv)
    key_path = "/enc-parallel/key.bin"
    server.state.add(key_path, key)
    server.state.fail_next(key_path, 1, status=503)
    segments = []
    for index in range(4):
        path = f"/enc-parallel/{index}.ts"
        server.state.add(path, ciphertext)
        segments.append(
            Segment(
                idx=index,
                url=server.url(path),
                key_uri=server.url(key_path),
                iv="0x" + iv.hex(),
                extra={"encryption": "AES-128"},
            )
        )
    out = tmp_path / "enc-parallel"

    with Downloader(settings.download) as dl:
        result = dl.download_segments(segments, out, workers=4, decrypt=True)

    assert result.ok and result.decrypted == 4
    assert [(out / f"{index:05d}.ts").read_bytes() for index in range(4)] == [plain] * 4
    # One failed key request plus one successful retry; the rest hit KeyRing's cache.
    assert server.state.count(key_path) == 2


# ---- 206 range boundaries and transfer budgets ----------------------------


def test_206_without_content_range_is_capped_by_requested_range(
    settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    payload = _payload(200)
    url = "https://cdn.example/v/legacy-no-range-header.bin"
    dest = tmp_path / "legacy-no-range-header.bin"
    seen: list[dict[str, str]] = []
    oversent = payload[10:20] + b"oversent" * 1000

    with downloader(settings) as dl:

        def fake_open(_url: str, headers: dict[str, str]) -> httpx.Response:
            seen.append(headers)
            return _stream_response(206, {}, oversent, url)

        monkeypatch.setattr(dl, "_open_stream", fake_open)
        result = dl.download_file(url, dest, byte_range=(10, 19))

    assert dest.read_bytes() == payload[10:20]
    assert result.bytes_written == 10
    assert [item.get("Range") for item in seen] == ["bytes=10-19"]


def test_206_without_content_range_and_without_bound_is_rejected(
    settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings.download.retries = 0
    url = "https://cdn.example/v/unbounded-206.bin"
    dest = tmp_path / "unbounded-206.bin"
    calls = {"count": 0}

    with downloader(settings) as dl:

        def fake_open(_url: str, _headers: dict[str, str]) -> httpx.Response:
            calls["count"] += 1
            return _stream_response(206, {}, b"unbounded body", url)

        monkeypatch.setattr(dl, "_open_stream", fake_open)
        with pytest.raises(DownloadError) as info:
            dl.download_file(url, dest)

    assert calls["count"] == 1
    assert "Content-Range" in str(info.value)
    assert not dest.exists()


def test_206_oversent_body_is_capped_by_content_range(
    settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    payload = _payload(200)
    url = "https://cdn.example/v/oversent-206.bin"
    dest = tmp_path / "oversent-206.bin"
    body = payload + b"Z" * 100_000
    calls: list[dict[str, str]] = []

    with downloader(settings) as dl:

        def fake_open(_url: str, headers: dict[str, str]) -> httpx.Response:
            calls.append(headers)
            return _stream_response(206, {"content-range": "bytes 0-99/200"}, body, url)

        monkeypatch.setattr(dl, "_open_stream", fake_open)
        result = dl.download_file(url, dest, byte_range=(0, 99))

    assert dest.read_bytes() == payload[:100]
    assert result.bytes_written == 100
    assert len(calls) == 1


def test_short_206_is_resumed_until_requested_range_is_complete(
    settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    payload = _payload(1000)
    url = "https://cdn.example/v/short-206.bin"
    dest = tmp_path / "short-206.bin"
    seen: list[str | None] = []

    with downloader(settings) as dl:

        def fake_open(_url: str, headers: dict[str, str]) -> httpx.Response:
            range_header = headers.get("Range")
            seen.append(range_header)
            if range_header == "bytes=200-699":
                body = payload[200:400]
                content_range = "bytes 200-399/1000"
            elif range_header == "bytes=400-699":
                body = payload[400:700]
                content_range = "bytes 400-699/1000"
            else:
                raise AssertionError(f"unexpected Range header: {range_header!r}")
            return httpx.Response(
                206,
                headers={"content-range": content_range, "content-length": str(len(body))},
                content=body,
                request=httpx.Request("GET", url),
            )

        monkeypatch.setattr(dl, "_open_stream", fake_open)
        result = dl.download_file(url, dest, byte_range=(200, 699))

    assert seen == ["bytes=200-699", "bytes=400-699"]
    assert dest.read_bytes() == payload[200:700]
    assert result.bytes_written == 500
    assert result.resumed_bytes == 200


def test_206_unknown_expected_total_keeps_received_size_semantics(
    settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    payload = _payload(200)
    url = "https://cdn.example/v/no-expected-total-206.bin"
    dest = tmp_path / "no-expected-total-206.bin"

    with downloader(settings) as dl:

        def fake_open(_url: str, _headers: dict[str, str]) -> httpx.Response:
            return httpx.Response(
                206,
                headers={"content-range": "bytes 0-99/200"},
                content=payload[:100],
                request=httpx.Request("GET", url),
            )

        monkeypatch.setattr(dl, "_open_stream", fake_open)
        result = dl.download_file(url, dest)

    assert dest.read_bytes() == payload[:100]
    assert result.bytes_written == 100


def test_transfer_stops_at_total_attempt_budget_even_with_progress(
    settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    payload = _payload(10)
    url = "https://cdn.example/v/trickle.bin"
    dest = tmp_path / "trickle.bin"
    monkeypatch.setattr(client_module, "_MAX_TRANSFER_ATTEMPTS", 3)
    calls: list[dict[str, str]] = []

    with downloader(settings) as dl:

        def fake_open(_url: str, headers: dict[str, str]) -> httpx.Response:
            index = len(calls)
            calls.append(headers)
            return httpx.Response(
                206,
                headers={
                    "content-range": f"bytes {index}-{index}/10",
                    "content-length": "1",
                },
                content=payload[index : index + 1],
                request=httpx.Request("GET", url),
            )

        monkeypatch.setattr(dl, "_open_stream", fake_open)
        with pytest.raises(DownloadError) as info:
            dl.download_file(url, dest, expected_size=len(payload))

    assert len(calls) == 3
    assert "上限" in str(info.value)
    part = dest.with_name(dest.name + ".part")
    assert part.read_bytes() == payload[:3]
    assert not dest.exists()


def test_transfer_stops_at_total_time_budget_even_with_progress(
    settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    payload = _payload(10)
    url = "https://cdn.example/v/trickle-time.bin"
    dest = tmp_path / "trickle-time.bin"
    monkeypatch.setattr(client_module, "_MAX_TRANSFER_ATTEMPTS", 100)
    monkeypatch.setattr(client_module, "_MAX_TRANSFER_SECONDS", 3)
    clock = {"now": 0.0}

    def monotonic() -> float:
        clock["now"] += 1.0
        return clock["now"]

    monkeypatch.setattr(
        client_module,
        "time",
        SimpleNamespace(monotonic=monotonic, sleep=lambda _seconds: None),
    )
    calls: list[dict[str, str]] = []

    with downloader(settings) as dl:

        def fake_open(_url: str, headers: dict[str, str]) -> httpx.Response:
            index = len(calls)
            calls.append(headers)
            return httpx.Response(
                206,
                headers={
                    "content-range": f"bytes {index}-{index}/10",
                    "content-length": "1",
                },
                content=payload[index : index + 1],
                request=httpx.Request("GET", url),
            )

        monkeypatch.setattr(dl, "_open_stream", fake_open)
        with pytest.raises(DownloadError) as info:
            dl.download_file(url, dest, expected_size=len(payload))

    assert "耗时" in str(info.value)
    assert clock["now"] > 3
    assert 0 < len(calls) < len(payload)
    part = dest.with_name(dest.name + ".part")
    assert part.read_bytes() == payload[: len(calls)]
    assert not dest.exists()
