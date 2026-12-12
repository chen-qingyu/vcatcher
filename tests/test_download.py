import time
from pathlib import Path
from typing import TYPE_CHECKING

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
    from vcatcher.download.progress import ProgressEvent

PAYLOAD = bytes(range(256)) * 16  # 4 KiB, deterministic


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
    # Resume from what actually reached disk (a partial chunk is discarded).
    offset = int(requests[-1]["range"][len("bytes=") : -1])
    assert 0 < offset <= 1500
    assert result.resumed_bytes == offset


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
