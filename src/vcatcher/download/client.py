"""HTTP download engine: resumable files, parallel segments, retries, throttling.

Every file lands in ``<name>.part`` and is renamed only when complete, so
"file exists" means "file is whole"; resume is a ``Range: bytes=<have>-`` request.
"""

import contextlib
import logging
import threading
import time
from collections.abc import Iterable, Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path

import httpx

from ..config import CHUNK_SIZE, DEFAULT_USER_AGENT, DOWNLOAD_TIMEOUT, RETRY_BACKOFF, DownloadSettings
from ..media.classify import url_path_extension
from ..models import Segment
from .fsutil import replace_with_retry, unlink_with_retry
from .hls_crypto import DecryptError, KeyRing, decrypt_file, parse_iv
from .limiter import RateLimiter
from .progress import ProgressCallback, ProgressEvent, ProgressTracker

logger = logging.getLogger("vcatcher.download")

RETRYABLE_STATUS = frozenset({408, 425, 429, 500, 502, 503, 504})
# Headers that must never be replayed: they would corrupt a fresh request.
_DROP_HEADERS = frozenset(
    {
        "range",
        "host",
        "connection",
        "content-length",
        "transfer-encoding",
        "accept-encoding",
        "keep-alive",
        "upgrade",
        "proxy-connection",
        "te",
        "trailer",
    }
)


class DownloadError(RuntimeError):
    """A download failed permanently (after retries or on a non-retryable error)."""

    def __init__(
        self,
        message: str,
        *,
        url: str = "",
        status: int | None = None,
        attempts: int = 0,
    ) -> None:
        super().__init__(message)
        self.url = url
        self.status = status
        self.attempts = attempts


class _Retryable(Exception):
    """Internal marker: the same request may succeed if repeated."""


class _Restart(Exception):
    """The partial file cannot be resumed: delete it and fetch from zero."""


@dataclass(slots=True)
class DownloadResult:
    path: Path
    bytes_written: int
    #: Bytes that were already on disk and therefore not re-downloaded.
    resumed_bytes: int = 0
    attempts: int = 1
    already_complete: bool = False


@dataclass
class SegmentResult:
    files: list[Path] = field(default_factory=list)
    completed: int = 0
    skipped: int = 0
    failed: int = 0
    bytes_written: int = 0
    errors: list[str] = field(default_factory=list)
    #: HTTP statuses of failed segments; 401/403 mean "access denied", not "try again".
    statuses: set[int] = field(default_factory=set)
    #: Segments that were AES-128 encrypted and got decrypted on the way in.
    decrypted: int = 0

    @property
    def ok(self) -> bool:
        return self.failed == 0


def build_headers(observed: Mapping[str, str] | None) -> dict[str, str]:
    """Replay the browser's headers, filling gaps with sensible defaults."""
    headers: dict[str, str] = {}
    for key, value in (observed or {}).items():
        name = str(key).strip()
        if not name or name.startswith(":") or name.lower() in _DROP_HEADERS:
            continue
        if value is None:
            continue
        headers[name] = str(value)

    if "user-agent" not in {name.lower() for name in headers}:
        headers["User-Agent"] = DEFAULT_USER_AGENT
    # Byte-exact ranges and resume offsets require the raw body.
    headers["Accept-Encoding"] = "identity"
    return headers


class Downloader:
    """Reusable downloader for one media task (and its segments)."""

    def __init__(
        self,
        settings: DownloadSettings,
        observed_headers: Mapping[str, str] | None = None,
        *,
        on_progress: ProgressCallback | None = None,
        proxy: str = "",
    ) -> None:
        self.settings = settings
        self.headers = build_headers(observed_headers)
        self.limiter = RateLimiter(settings.rate_limit_kbps)
        self.on_progress = on_progress
        self._client = httpx.Client(
            headers=self.headers,
            timeout=httpx.Timeout(DOWNLOAD_TIMEOUT),
            follow_redirects=True,
            proxy=proxy or None,
        )
        self._closed = False
        self.bytes_done = 0

    def close(self) -> None:
        if not self._closed:
            self._client.close()
            self._closed = True

    def __enter__(self) -> Downloader:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def download_file(
        self,
        url: str,
        dest: Path,
        *,
        expected_size: int | None = None,
        byte_range: tuple[int, int] | None = None,
        resume: bool | None = None,
    ) -> DownloadResult:
        """Download ``url`` to ``dest`` atomically, resuming when possible."""
        dest = Path(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        part = dest.with_name(dest.name + ".part")
        use_resume = True if resume is None else resume

        expected_total = _range_length(byte_range) if byte_range else expected_size

        if dest.exists():
            size = dest.stat().st_size
            if expected_total is None or size == expected_total:
                return DownloadResult(dest, size, already_complete=True)
            # A finished file with the wrong size is stale: start over.
            unlink_with_retry(dest)
        if not use_resume and part.exists():
            unlink_with_retry(part)

        resumed_bytes = 0
        attempts = 0
        last_error: Exception | None = None

        while True:
            attempts += 1
            have = part.stat().st_size if part.exists() else 0
            if expected_total is not None and have >= expected_total:
                break
            try:
                resumed_bytes = max(
                    resumed_bytes,
                    self._stream_to_part(url, part, have, byte_range, expected_total),
                )
                break
            except _Restart as exc:
                if not part.exists():
                    raise DownloadError(str(exc), url=url) from exc
                logger.debug("restarting %s from zero: %s", url, exc)
                unlink_with_retry(part)
                continue
            except _Retryable as exc:
                last_error = exc
                if attempts > self.settings.retries:
                    raise DownloadError(
                        f"下载失败（已重试 {self.settings.retries} 次）：{exc}",
                        url=url,
                        attempts=attempts,
                    ) from exc
                delay = RETRY_BACKOFF * (2 ** (attempts - 1))
                logger.debug("retry %s in %.1fs: %s", url, delay, exc)
                time.sleep(delay)

        size = part.stat().st_size if part.exists() else 0
        if expected_total is not None and size != expected_total:
            raise DownloadError(
                f"下载不完整：{size}/{expected_total} 字节",
                url=url,
                attempts=attempts,
            )
        if size == 0:
            unlink_with_retry(part)
            raise DownloadError("服务器返回空响应", url=url, attempts=attempts)

        replace_with_retry(part, dest)
        if last_error is not None:
            logger.debug("recovered after %d attempts: %s", attempts, url)
        return DownloadResult(dest, size, resumed_bytes, attempts)

    def _stream_to_part(
        self,
        url: str,
        part: Path,
        have: int,
        byte_range: tuple[int, int] | None,
        expected_total: int | None,
    ) -> int:
        """Stream into ``part``; returns how many bytes were skipped by resuming."""
        base = byte_range[0] if byte_range else 0
        request_start = base + have
        request_end = byte_range[1] if byte_range else None
        if request_end is not None and request_start > request_end:
            return 0

        headers: dict[str, str] = {}
        if request_start > 0 or byte_range is not None:
            headers["Range"] = f"bytes={request_start}-" + (
                str(request_end) if request_end is not None else ""
            )

        try:
            response = self._client.send(
                self._client.build_request("GET", url, headers=headers), stream=True
            )
        except httpx.HTTPError as exc:
            raise _Retryable(f"请求失败：{exc}") from exc

        try:
            status = response.status_code
            if status == 416:
                # The part may already hold the whole segment: a previous run
                # died between writing it and renaming it into place.
                total = _content_range_total(response.headers.get("content-range"))
                if have and total is not None and have == total:
                    return have
                raise _Restart(f"HTTP 416：已有 {have} 字节，服务器不接受该起点")
            if status in RETRYABLE_STATUS:
                raise _Retryable(f"HTTP {status}")
            if status >= 400:
                raise DownloadError(f"HTTP {status}", url=url, status=status)

            if status == 206:
                mode = "ab" if have else "wb"
                skip = 0
                take = None
                resumed = have if have else 0
            elif status == 200:
                resumed = 0
                if byte_range is None:
                    # Plain request, or Range ignored: the body starts at 0.
                    mode = "wb"
                    skip = 0
                    take = None
                else:
                    # Ranged request answered with the whole resource.
                    if have:
                        # A partial file cannot be resumed, but the whole body is
                        # here: drop the part and slice from the base offset.
                        raise _Restart("服务器不支持 Range，无法续传")
                    mode, skip = "wb", byte_range[0]
                    take = _range_length(byte_range)
            else:  # 2xx oddities (204 etc.) carry no body
                raise DownloadError(f"意外的响应状态 HTTP {status}", url=url, status=status)

            # Direct files carry no expected size, but Content-Length still lets
            # the UI show a percentage instead of a growing byte counter.
            progress_total = expected_total
            if progress_total is None and status == 200 and byte_range is None:
                declared = response.headers.get("content-length")
                if declared and declared.isdigit():
                    progress_total = int(declared)

            written = 0
            try:
                with part.open(mode) as fh:
                    for chunk in _iter_payload(
                        response, skip, take, self._read_size()
                    ):
                        self.limiter.acquire(len(chunk))
                        fh.write(chunk)
                        written += len(chunk)
                        self._notify(len(chunk), progress_total)
            except httpx.HTTPError as exc:
                raise _Retryable(f"传输中断：{exc}") from exc

            if written == 0 and mode == "wb":
                raise _Retryable("响应体为空")
            return resumed
        finally:
            response.close()

    def download_segments(
        self,
        segments: Iterable[Segment],
        dest_dir: Path,
        *,
        workers: int | None = None,
        init: Segment | None = None,
        on_progress: ProgressCallback | None = None,
        decrypt: bool = False,
        sequence_base: int | None = None,
    ) -> SegmentResult:
        """Download a playlist's fragments in parallel into ``dest_dir``.

        ``decrypt=True`` handles ``EXT-X-KEY:METHOD=AES-128`` streams: the key is
        fetched once per URI with the same headers as the media, and each segment
        is written decrypted (so resume and merging see plain files).
        """
        dest_dir = Path(dest_dir)
        dest_dir.mkdir(parents=True, exist_ok=True)
        segments = list(segments)
        worker_count = max(1, workers or self.settings.segment_workers)
        result = SegmentResult()

        keys = KeyRing(self._fetch_bytes) if decrypt else None
        if keys is not None and not any(segment.key_uri for segment in segments):
            keys = None

        if init is not None:
            init_path = dest_dir / f"init{_extension(init.url)}"
            try:
                self.download_file(init.url, init_path, byte_range=init.byte_range)
                result.files.append(init_path)
            except DownloadError as exc:
                result.failed += 1
                result.errors.append(f"init: {exc}")
                return result

        targets = [(segment, dest_dir / _segment_name(segment)) for segment in segments]
        tracker = ProgressTracker(
            len(targets), label=dest_dir.name, callback=on_progress or self.on_progress
        )
        lock = threading.Lock()

        def fetch(segment: Segment, target: Path) -> None:
            nonlocal result
            existing = target.stat().st_size if target.exists() else 0
            expected = _range_length(segment.byte_range) if segment.byte_range else None
            encrypted = bool(segment.key_uri and keys is not None)
            if existing and (expected is None or existing == expected):
                with lock:
                    result.skipped += 1
                tracker.add_segment(existing)
                return
            if encrypted:
                try:
                    size = self._download_encrypted(segment, target, keys, sequence_base)
                except (DownloadError, DecryptError, OSError) as exc:
                    with lock:
                        result.failed += 1
                        result.errors.append(f"#{segment.idx}: {_segment_error(exc)}")
                        status = getattr(exc, "status", None)
                        if status is not None:
                            result.statuses.add(status)
                    tracker.add_segment()
                    return
                with lock:
                    result.completed += 1
                    result.decrypted += 1
                tracker.add_segment(size)
                return
            try:
                done = self.download_file(segment.url, target, byte_range=segment.byte_range)
            except (DownloadError, OSError) as exc:
                with lock:
                    result.failed += 1
                    result.errors.append(f"#{segment.idx}: {_segment_error(exc)}")
                    if getattr(exc, "status", None) is not None:
                        result.statuses.add(exc.status)
                tracker.add_segment()
                return
            with lock:
                result.completed += 1
                result.bytes_written += done.bytes_written
            tracker.add_segment(done.bytes_written)

        with ThreadPoolExecutor(max_workers=worker_count, thread_name_prefix="vcatcher-seg") as pool:
            futures = [pool.submit(fetch, segment, target) for segment, target in targets]
            for future in as_completed(futures):
                future.result()

        result.files.extend(target for _, target in targets if target.exists())
        if not result.ok:
            logger.warning(
                "%d/%d segments failed in %s", result.failed, len(targets), dest_dir
            )
        return result

    def _download_encrypted(
        self, segment: Segment, target: Path, keys: KeyRing, sequence_base: int | None
    ) -> int:
        """Download one AES-128 segment, write the plaintext, return its size."""
        if target.exists():
            # Ciphertext from a pre-decryption run, or a partial file.
            unlink_with_retry(target)

        key = keys.key(segment.key_uri or "")
        sequence = (
            sequence_base + segment.idx if sequence_base is not None and segment.idx >= 0 else None
        )
        iv = parse_iv(segment.iv, sequence)
        if iv is None:
            raise DecryptError("分片声明了 AES-128 但没有 IV，也无法推断序号")

        cipher = target.with_name(target.name + ".enc")
        try:
            self.download_file(segment.url, cipher, byte_range=segment.byte_range)
            decrypt_file(cipher, target, key, iv)
        finally:
            unlink_with_retry(cipher)
        return target.stat().st_size if target.exists() else 0

    def _fetch_bytes(self, url: str) -> bytes:
        """Fetch a small resource (an AES key) with the task's headers."""
        response = self._client.get(url)
        if response.status_code >= 400:
            raise DecryptError(f"获取解密密钥失败：HTTP {response.status_code}")
        return response.content

    def _read_size(self) -> int:
        """Read granularity: smaller reads when throttling for smooth pacing."""
        size = max(256, int(CHUNK_SIZE))
        if self.limiter.enabled:
            smooth = int(max(16 * 1024, self.limiter.rate // 8))
            size = min(size, smooth)
        return size

    def _notify(self, nbytes: int, expected_total: int | None) -> None:
        self.bytes_done += nbytes
        if self.on_progress is None:
            return
        with contextlib.suppress(Exception):  # callbacks must not break transfers
            self.on_progress(
                ProgressEvent(bytes_done=self.bytes_done, bytes_total=expected_total)
            )


def _iter_payload(
    response: httpx.Response, skip: int, take: int | None, chunk_size: int
) -> Iterator[bytes]:
    """Yield body bytes, dropping the first ``skip`` and stopping after ``take``."""
    position = 0
    remaining = take
    for chunk in response.iter_bytes(int(chunk_size) or 65536):
        if not chunk:
            continue
        start = position
        position += len(chunk)
        if position <= skip:
            continue
        data = chunk[max(0, skip - start) :]
        if not data:
            continue
        if remaining is not None:
            if len(data) >= remaining:
                yield data[:remaining]
                return
            remaining -= len(data)
        yield data


def _content_range_total(value: str | None) -> int | None:
    """``Content-Range: bytes */1234`` → 1234 (only used on 416 responses)."""
    if not value or "*/" not in value:
        return None
    spec = value.split("*/", 1)[1].strip()
    return int(spec) if spec.isdigit() else None


def _range_length(byte_range: tuple[int, int]) -> int:
    return byte_range[1] - byte_range[0] + 1


def _extension(url: str) -> str:
    return url_path_extension(url) or ".bin"


def _segment_error(exc: Exception) -> str:
    """One bad segment must not abort the other 2000; keep the message readable."""
    if isinstance(exc, (DownloadError, DecryptError)):
        return str(exc)
    return f"写入文件失败（被杀软、同步盘或另一个下载进程占用？）：{exc}"


def _segment_name(segment: Segment) -> str:
    return f"{segment.idx:05d}{_extension(segment.url)}"
