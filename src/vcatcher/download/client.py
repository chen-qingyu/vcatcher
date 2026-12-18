"""HTTP download engine: resumable files, parallel segments, retries, throttling.

Every file lands in ``<name>.part`` and is renamed only when complete, so
"file exists" means "file is whole"; resume is a ``Range: bytes=<have>-`` request.
"""

import contextlib
import logging
import queue
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Self

import httpx

from ..config import CHUNK_SIZE, DEFAULT_USER_AGENT, DOWNLOAD_TIMEOUT, RETRY_BACKOFF, DownloadSettings
from ..media.classify import url_path_extension
from ..media.wrapped import PNG_SIGNATURE, WrappedPngError, iter_unwrap_png
from .fsutil import replace_with_retry, unlink_with_retry
from .hls_crypto import DecryptError, KeyRing, decrypt_file, looks_like_plaintext, parse_iv
from .limiter import RateLimiter
from .progress import ProgressCallback, ProgressEvent, ProgressTracker

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator, Mapping

    from ..models import Segment


logger = logging.getLogger("vcatcher.download")

RETRYABLE_STATUS = frozenset({408, 425, 429, *range(500, 600)})

#: Hard ceiling on requests for one object, even while every request makes
#: progress. The configured ``retries`` budget still applies to stalled rounds.
_MAX_TRANSFER_ATTEMPTS = 200
#: Hard wall-clock ceiling for one file transfer; long enough for large media
#: on slow links, short enough to bound a server that trickles bytes forever.
_MAX_TRANSFER_SECONDS = 6 * 60 * 60
#: AES block size; decrypted plaintext is at most this many bytes shorter than
#: the ciphertext it came from.
_AES_BLOCK_SIZE = 16

_HTTP_OK = 200
_HTTP_PARTIAL_CONTENT = 206
#: Access-denied status: retried once, because CDNs also use it for throttling.
_HTTP_FORBIDDEN = 403
#: First status that means the server refused the request instead of answering it.
_HTTP_ERROR_THRESHOLD = 400
_HTTP_RANGE_NOT_SATISFIABLE = 416
#: CDNs reject the odd burst request with 403; retry it once, briefly.
_FORBIDDEN_RETRY_DELAY = 0.3
#: Cap on those retries per downloader, so a dead token fails fast instead of
#: doubling the request count of a 2000-segment playlist.
_FORBIDDEN_RETRY_BUDGET = 12
#: Consecutive 403s that mean "the CDN is throttling this batch", not one bad request.
_SLOW_AFTER_FORBIDDEN = 3
#: Seconds between requests while throttled.
_SLOW_GAP = 0.25
#: Consecutive successes that let us speed back up.
_SLOW_RECOVER_AFTER = 5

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
        """Initialize the error with the request context the UI reports."""
        super().__init__(message)
        self.url = url
        self.status = status
        self.attempts = attempts


class _RetryableError(Exception):
    """Internal marker: the same request may succeed if repeated."""


class _WrappedFullBodyNeededError(Exception):
    """The PNG body arrived from an encoded Range and must be fetched whole."""


class _RestartError(Exception):
    """The partial file cannot be resumed: delete it and fetch from zero."""


class _CancelledError(Exception):
    """The caller asked to stop; nothing is wrong with the transfer itself."""


@dataclass(slots=True)
class DownloadResult:
    """What one finished file download produced."""

    path: Path
    bytes_written: int
    #: Bytes that were already on disk and therefore not re-downloaded.
    resumed_bytes: int = 0
    attempts: int = 1
    already_complete: bool = False


@dataclass
class SegmentResult:
    """Aggregate outcome of a parallel segment download."""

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
        """Return whether every segment was written successfully."""
        return self.failed == 0


@dataclass(slots=True)
class _Transfer:
    """How one response body must be written into a ``.part`` file."""

    mode: str
    skip: int = 0
    take: int | None = None
    resumed: int = 0


@dataclass(slots=True)
class _SegmentJob:
    """State shared by the worker threads of one segment batch."""

    result: SegmentResult
    tracker: ProgressTracker
    keys: KeyRing | None
    sequence_base: int | None
    lock: threading.Lock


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
        """Create a downloader bound to one task's settings and headers."""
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
        self._cancel = threading.Event()
        self._forbidden_retries = 0
        self._forbidden_lock = threading.Lock()
        self._throttle_lock = threading.Lock()
        self._forbidden_streak = 0
        self._ok_streak = 0
        self._slow = False
        self._next_slot = 0.0
        self._wrapped_lock = threading.Lock()
        self._wrapped_urls: set[str] = set()
        self.bytes_done = 0

    def cancel(self) -> None:
        """Ask every in-flight transfer to stop at the next chunk boundary."""
        self._cancel.set()

    def _claim_forbidden_retry(self) -> bool:
        """Allow one short retry per 403, within a per-downloader budget."""
        with self._forbidden_lock:
            if self._forbidden_retries >= _FORBIDDEN_RETRY_BUDGET:
                return False
            self._forbidden_retries += 1
            return True

    def _is_known_wrapped(self, url: str) -> bool:
        """Return whether an earlier response proved ``url`` is PNG-wrapped."""
        with self._wrapped_lock:
            return url in self._wrapped_urls

    def _remember_wrapped(self, url: str) -> None:
        """Remember a wrapped URL so later ranges fetch it without Range."""
        with self._wrapped_lock:
            self._wrapped_urls.add(url)

    def _note_forbidden(self) -> None:
        """Count a 403 and start pacing when they come in bursts."""
        with self._throttle_lock:
            self._forbidden_streak += 1
            self._ok_streak = 0
            if not self._slow and self._forbidden_streak >= _SLOW_AFTER_FORBIDDEN:
                self._slow = True
                logger.info("服务器开始拒绝请求，临时降低下载频率")

    def _note_success(self) -> None:
        """Count a success and stop pacing once the CDN stops complaining."""
        with self._throttle_lock:
            self._ok_streak += 1
            self._forbidden_streak = 0
            if self._slow and self._ok_streak >= _SLOW_RECOVER_AFTER:
                self._slow = False
                logger.info("服务器恢复响应，下载频率恢复正常")

    def _pace(self) -> None:
        """Space requests out while throttled; a no-op at full speed."""
        with self._throttle_lock:
            if not self._slow:
                return
            now = time.monotonic()
            wait = max(0.0, self._next_slot - now)
            self._next_slot = max(now, self._next_slot) + _SLOW_GAP
        if wait > 0:
            time.sleep(wait)

    @property
    def cancelled(self) -> bool:
        """Return whether :meth:`cancel` has been called."""
        return self._cancel.is_set()

    def close(self) -> None:
        """Close the underlying HTTP client once."""
        if not self._closed:
            self._client.close()
            self._closed = True

    def __enter__(self) -> Self:
        """Return this downloader for use in a ``with`` block."""
        return self

    def __exit__(self, *exc_info: object) -> None:
        """Close the downloader when the ``with`` block ends."""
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

        complete = _check_destination(dest, part, expected_total, use_resume=use_resume)
        if complete is not None:
            return complete

        attempts, resumed_bytes, recovered = self._transfer(url, part, byte_range, expected_total)
        size = _verified_size(part, expected_total, url, attempts)
        replace_with_retry(part, dest)
        if recovered:
            logger.debug("recovered after %d attempts: %s", attempts, url)
        return DownloadResult(dest, size, resumed_bytes, attempts)

    def _transfer(  # noqa: C901 - retry, budget and short-response progress paths
        self,
        url: str,
        part: Path,
        byte_range: tuple[int, int] | None,
        expected_total: int | None,
    ) -> tuple[int, int, bool]:
        """Run the request loop, retrying while the failure looks transient."""
        resumed_bytes = 0
        attempts = 0
        recovered = False
        forbidden_retried = False
        # Failures after adding bytes are progress, not a reason to give up.
        # Only consecutive requests that leave the part file unchanged use up
        # the configured retry budget. This matters for CDNs that cut every
        # response early: each Range request still advances the file.
        stalled_attempts = 0
        started = time.monotonic()
        while True:
            if self._cancel.is_set():
                raise _CancelledError("已中断")
            if attempts >= _MAX_TRANSFER_ATTEMPTS:
                raise DownloadError(
                    f"下载失败（已达到最多 {_MAX_TRANSFER_ATTEMPTS} 次尝试的上限）",
                    url=url,
                    attempts=attempts,
                )
            if time.monotonic() - started > _MAX_TRANSFER_SECONDS:
                raise DownloadError(
                    f"下载失败（总耗时超过 {_MAX_TRANSFER_SECONDS:.0f} 秒上限）",
                    url=url,
                    attempts=attempts,
                )
            attempts += 1
            have = part.stat().st_size if part.exists() else 0
            if expected_total is not None and have >= expected_total:
                return attempts, resumed_bytes, recovered
            self._pace()
            try:
                resumed_bytes = max(
                    resumed_bytes,
                    self._stream_to_part(url, part, have, byte_range, expected_total),
                )
            except _RestartError as exc:
                if not part.exists():
                    raise DownloadError(str(exc), url=url) from exc
                logger.debug("restarting %s from zero: %s", url, exc)
                unlink_with_retry(part)
                continue
            except _RetryableError as exc:
                recovered = True
                stalled_attempts, delay = self._retry_delay(url, part, have, stalled_attempts, exc, attempts)
                logger.debug("retry %s in %.1fs: %s", url, delay, exc)
                time.sleep(delay)
                continue
            except DownloadError as exc:
                if self._retry_forbidden(exc, already_retried=forbidden_retried):
                    forbidden_retried = True
                    continue
                raise
            self._note_success()
            have_after = part.stat().st_size if part.exists() else 0
            if expected_total is not None and have_after < expected_total:
                # A compliant but short 206 (or a 200 that ended early) made
                # progress; request the remainder instead of failing at the end.
                continue
            return attempts, resumed_bytes, recovered

    def _retry_delay(  # noqa: PLR0913, PLR0917 - each value is a distinct piece of transfer state
        self,
        url: str,
        part: Path,
        have: int,
        stalled_attempts: int,
        exc: _RetryableError,
        attempts: int,
    ) -> tuple[int, float]:
        """Update the stalled-retry streak and return its backoff delay."""
        after = part.stat().st_size if part.exists() else 0
        if after > have:
            stalled_attempts = 0
        else:
            stalled_attempts += 1
        if stalled_attempts > self.settings.retries:
            raise DownloadError(
                f"下载失败（已重试 {self.settings.retries} 次）：{exc}",
                url=url,
                attempts=attempts,
            ) from exc
        # Back off from the start again after making progress; retry the same
        # delay when a stalled attempt repeats.
        delay = RETRY_BACKOFF * (2 ** max(0, stalled_attempts - 1))
        return stalled_attempts, delay

    def _retry_forbidden(self, exc: DownloadError, *, already_retried: bool) -> bool:
        """Count a 403 and decide whether the caller should retry it once."""
        if exc.status != _HTTP_FORBIDDEN:
            return False
        self._note_forbidden()
        if already_retried or not self._claim_forbidden_retry():
            return False
        logger.debug("retrying 403 for %s", exc.url)
        time.sleep(_FORBIDDEN_RETRY_DELAY)
        return True

    def _stream_to_part(  # noqa: C901, PLR0912, PLR0915 - Range refetch and wrapped-body sharing
        self,
        url: str,
        part: Path,
        have: int,
        byte_range: tuple[int, int] | None,
        expected_total: int | None,
    ) -> int:
        """Stream into ``part``; returns how many bytes were skipped by resuming."""
        base = byte_range[0] if byte_range else 0
        request_end = byte_range[1] if byte_range else None
        wrapped = self._is_known_wrapped(url)
        skip_range = wrapped
        refetched = False
        while True:
            request_start = base + (0 if skip_range else have)
            if request_end is not None and request_start > request_end:
                return 0
            headers = {} if skip_range else _range_headers(request_start, request_end, byte_range)
            response = self._open_stream(url, headers)
            try:
                status = response.status_code
                if status == _HTTP_RANGE_NOT_SATISFIABLE:
                    # The part may already hold the whole segment: a previous run
                    # died between writing it and renaming it into place.
                    if _satisfied_part(response, have):
                        return have
                    if byte_range is not None and have == 0 and not refetched and not wrapped:
                        # Compressed wrapped bodies are smaller than their
                        # plaintext ranges, so a server honoring Range on the
                        # encoded bytes may answer 416. Probe the object whole
                        # once; ordinary binaries still fail if the slice is
                        # outside the resource.
                        refetched = True
                        skip_range = True
                        continue
                    raise _RestartError(f"HTTP 416：已有 {have} 字节，服务器不接受该起点")
                if (
                    status == _HTTP_PARTIAL_CONTENT
                    and not wrapped
                    and not refetched
                    and _content_type(response) == "image/png"
                ):
                    # Range was answered on the encoded PNG body. Discard the
                    # slice and fetch the complete object without Range once.
                    refetched = True
                    wrapped = True
                    skip_range = True
                    self._remember_wrapped(url)
                    continue
                chunks: Iterator[bytes] | None = None
                if status == _HTTP_PARTIAL_CONTENT and not wrapped:
                    chunks = _iter_response(response)
                    prefix = b""
                    while len(prefix) < len(PNG_SIGNATURE):
                        try:
                            piece = next(chunks)
                        except StopIteration:
                            break
                        if piece:
                            prefix += piece
                    if prefix.startswith(PNG_SIGNATURE):
                        if refetched:
                            raise DownloadError(
                                "服务器持续返回 PNG 包装响应的部分切片，无法取得完整编码体",
                                url=url,
                                status=status,
                            ) from None
                        refetched = True
                        wrapped = True
                        skip_range = True
                        self._remember_wrapped(url)
                        continue
                    chunks = _prepend(prefix, chunks)
                partial_limit: int | None = None
                if status == _HTTP_PARTIAL_CONTENT:
                    partial_limit = _check_partial_response(
                        response,
                        request_start,
                        request_end,
                        expected_total,
                        byte_range,
                        have=have,
                    )
                if wrapped:
                    if status == _HTTP_PARTIAL_CONTENT:
                        raise DownloadError(
                            "服务器只返回了部分 PNG 包装响应，无法解码完整对象",
                            url=url,
                            status=status,
                        )
                    if status != _HTTP_OK:
                        _plan_transfer(status, 0, None, url)
                        raise DownloadError(f"意外的响应状态 HTTP {status}", url=url, status=status)
                    # A wrapped object is fetched whole and sliced after decoding:
                    # its HLS byte ranges address plaintext, not PNG bytes.
                    plan = _Transfer(
                        mode="wb",
                        skip=base,
                        take=_range_length(byte_range) if byte_range else None,
                    )
                    progress_total = _progress_total(expected_total, status, byte_range, response)
                    return self._write_wrapped_png(
                        _iter_response(response),
                        url,
                        part,
                        plan,
                        progress_total,
                    )
                plan = _plan_transfer(
                    status,
                    have,
                    byte_range,
                    url,
                    partial_limit=partial_limit,
                )
                progress_total = _progress_total(expected_total, status, byte_range, response)
                try:
                    return self._write_body(
                        response,
                        part,
                        plan,
                        progress_total,
                        status=status,
                        url=url,
                        chunks=chunks,
                    )
                except _WrappedFullBodyNeededError:
                    if refetched:
                        raise DownloadError(
                            "服务器持续返回 PNG 包装响应的部分切片，无法取得完整编码体",
                            url=url,
                            status=status,
                        ) from None
                    refetched = True
                    wrapped = True
                    skip_range = True
                    self._remember_wrapped(url)
                    continue
            finally:
                response.close()

    def _open_stream(self, url: str, headers: dict[str, str]) -> httpx.Response:
        """Send a streaming GET; transport failures are worth retrying."""
        try:
            request = self._client.build_request("GET", url, headers=headers)
            return self._client.send(request, stream=True)
        except httpx.HTTPError as exc:
            raise _RetryableError(f"请求失败：{exc}") from exc

    def _write_body(  # noqa: C901, PLR0913 - response, plan and request context
        self,
        response: httpx.Response,
        part: Path,
        plan: _Transfer,
        progress_total: int | None,
        *,
        status: int,
        url: str,
        chunks: Iterator[bytes] | None = None,
    ) -> int:
        """Write the response body into ``part`` as ``plan`` describes."""
        if self._cancel.is_set():
            raise _CancelledError("已中断")
        content_type = _content_type(response)
        if chunks is None:
            chunks = _iter_response(response)
        prefix = b""
        if content_type == "image/png":
            wrapped = True
        else:
            # Trust the PNG signature for mislabelled bodies, without buffering
            # more than the signature before deciding how to stream them.
            while len(prefix) < len(PNG_SIGNATURE):
                try:
                    chunk = next(chunks)
                except StopIteration:
                    break
                if chunk:
                    prefix += chunk
            wrapped = prefix.startswith(PNG_SIGNATURE)
        if wrapped:
            self._remember_wrapped(url)
            if plan.mode == "ab" or plan.resumed or status == _HTTP_PARTIAL_CONTENT:
                # Range addresses encoded PNG bytes, not decoded plaintext. Let
                # the caller re-fetch the complete wrapped object once.
                raise _WrappedFullBodyNeededError
            return self._write_wrapped_png(
                _prepend(prefix, chunks),
                url,
                part,
                plan,
                progress_total,
            )
        written = 0
        with part.open(plan.mode) as fh:
            for chunk in _iter_payload(
                _prepend(prefix, chunks),
                plan.skip,
                plan.take,
                self._read_size(),
            ):
                if self._cancel.is_set():
                    raise _CancelledError("已中断")
                self.limiter.acquire(len(chunk))
                fh.write(chunk)
                written += len(chunk)
                self._notify(len(chunk), progress_total)

        if written == 0:
            # A zero-byte 206 must not make an already partial file look whole.
            raise _RetryableError("响应体为空")
        return plan.resumed

    def _write_wrapped_png(
        self,
        chunks: Iterator[bytes],
        url: str,
        part: Path,
        plan: _Transfer,
        progress_total: int | None,
    ) -> int:
        """Decode a PNG-wrapped response and write its (sliced) real payload."""
        if self._cancel.is_set():
            raise _CancelledError("已中断")
        written = 0
        try:
            decoded = _slice_chunks(iter_unwrap_png(chunks), plan.skip, plan.take)
            with part.open("wb") as fh:
                for chunk in decoded:
                    if self._cancel.is_set():
                        raise _CancelledError("已中断")
                    self.limiter.acquire(len(chunk))
                    fh.write(chunk)
                    written += len(chunk)
                    self._notify(len(chunk), progress_total)
        except WrappedPngError as exc:
            raise DownloadError(str(exc), url=url) from exc
        if written == 0:
            raise _RetryableError("解码后的响应体为空")
        return 0

    def download_segments(  # noqa: PLR0913 - one keyword per segment option; call sites stay explicit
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

        keys = self._key_ring(segments, decrypt)
        if init is not None and not self._download_init(init, dest_dir, result):
            return result

        targets = [(segment, dest_dir / _segment_name(segment)) for segment in segments]
        tracker = ProgressTracker(
            len(targets),
            label=dest_dir.name,
            callback=on_progress or self.on_progress,
        )
        job = _SegmentJob(
            result=result,
            tracker=tracker,
            keys=keys,
            sequence_base=sequence_base,
            lock=threading.Lock(),
        )

        tracker.start()
        pending: queue.Queue[tuple[Segment, Path]] = queue.Queue()
        for target_pair in targets:
            pending.put(target_pair)

        # Daemon threads: a download left running must never keep the interpreter
        # alive at exit (concurrent.futures' atexit join is where Ctrl+C used to
        # land, printing "Exception ignored on threading shutdown").
        workers = [
            threading.Thread(
                target=self._drain_segments,
                args=(pending, job),
                name=f"vcatcher-seg-{index}",
                daemon=True,
            )
            for index in range(worker_count)
        ]
        try:
            for worker in workers:
                worker.start()
            for worker in workers:
                worker.join()
        except KeyboardInterrupt, _CancelledError:
            # The workers are daemons, so returning now cannot block exit.
            self.cancel()
            raise
        finally:
            tracker.close()

        # A cancelled batch stops mid-queue; the few segments that happened to fail
        # before that are noise, and reporting them hides the real reason.
        if self.cancelled:
            raise _CancelledError("已中断")

        result.files.extend(target for _, target in targets if target.exists())
        if not result.ok:
            logger.warning("%d/%d segments failed in %s", result.failed, len(targets), dest_dir)
        return result

    def _drain_segments(self, pending: queue.Queue[tuple[Segment, Path]], job: _SegmentJob) -> None:
        """Take segment pairs off the queue until it drains or we are cancelled."""
        while True:
            try:
                segment, target = pending.get_nowait()
            except queue.Empty:
                return
            try:
                self._fetch_segment(segment, target, job)
            except _CancelledError:
                return
            except Exception as exc:
                # An unexpected bug must fail the batch, not silently remove
                # this segment from the merge and still report success.
                logger.exception("segment worker crashed")
                with job.lock:
                    job.result.failed += 1
                    job.result.errors.append(f"#{segment.idx}: 内部错误（{type(exc).__name__}）：{exc}")
                job.tracker.add_segment()
            finally:
                pending.task_done()

    def _key_ring(self, segments: list[Segment], decrypt: bool) -> KeyRing | None:
        """Build the key cache only when segments need whole-segment AES-128."""
        if not decrypt or not any(_is_aes128_segment(segment) for segment in segments):
            return None
        return KeyRing(self._fetch_bytes)

    def _download_init(self, init: Segment, dest_dir: Path, result: SegmentResult) -> bool:
        """Fetch the init segment; returns False when the batch must stop."""
        init_path = dest_dir / f"init{_extension(init.url)}"
        try:
            self.download_file(init.url, init_path, byte_range=init.byte_range)
        except DownloadError as exc:
            result.failed += 1
            result.errors.append(f"init: {exc}")
            return False
        result.files.append(init_path)
        return True

    def _fetch_segment(self, segment: Segment, target: Path, job: _SegmentJob) -> None:
        """Download one fragment and record the outcome on ``job``."""
        result = job.result
        existing = target.stat().st_size if target.exists() else 0
        expected = _range_length(segment.byte_range) if segment.byte_range else None
        encrypted = job.keys is not None and _is_aes128_segment(segment)
        if existing:
            if encrypted:
                complete = _plaintext_complete(target, expected)
            else:
                complete = expected is None or existing == expected
            if complete:
                with job.lock:
                    result.skipped += 1
                job.tracker.add_segment(existing)
                return
        if encrypted:
            try:
                size = self._download_encrypted(segment, target, job.keys, job.sequence_base)
            except (DownloadError, DecryptError, OSError) as exc:
                with job.lock:
                    result.failed += 1
                    result.errors.append(f"#{segment.idx}: {_segment_error(exc)}")
                    status = getattr(exc, "status", None)
                    if status is not None:
                        result.statuses.add(status)
                job.tracker.add_segment()
                return
            with job.lock:
                result.completed += 1
                result.decrypted += 1
            job.tracker.add_segment(size)
            return
        try:
            done = self.download_file(segment.url, target, byte_range=segment.byte_range)
        except (DownloadError, OSError) as exc:
            with job.lock:
                result.failed += 1
                result.errors.append(f"#{segment.idx}: {_segment_error(exc)}")
                if getattr(exc, "status", None) is not None:
                    result.statuses.add(exc.status)
            job.tracker.add_segment()
            return
        with job.lock:
            result.completed += 1
            result.bytes_written += done.bytes_written
        job.tracker.add_segment(done.bytes_written)

    def _download_encrypted(
        self, segment: Segment, target: Path, keys: KeyRing, sequence_base: int | None
    ) -> int:
        """Download one AES-128 segment, write the plaintext, return its size."""
        if target.exists():
            # Ciphertext from a pre-decryption run, or a partial file.
            unlink_with_retry(target)

        key = keys.key(segment.key_uri or "")
        sequence = sequence_base + segment.idx if sequence_base is not None and segment.idx >= 0 else None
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
        """Fetch a small resource (an AES key), retrying transient failures."""
        retries = max(0, self.settings.retries)
        last_error = ""
        last_status: int | None = None
        for attempt in range(retries + 1):
            try:
                response = self._client.get(url)
                status = response.status_code
                if status in RETRYABLE_STATUS:
                    last_error = f"HTTP {status}"
                    last_status = status
                elif status >= _HTTP_ERROR_THRESHOLD:
                    raise DecryptError(f"获取解密密钥失败：HTTP {status}", status=status)
                else:
                    return response.content
            except httpx.HTTPError as exc:
                last_error = str(exc)
                last_status = None
            if attempt >= retries:
                break
            time.sleep(RETRY_BACKOFF * (2**attempt))
        message = f"获取解密密钥失败（已重试 {retries} 次）：{last_error}"
        raise DecryptError(message, status=last_status)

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
            self.on_progress(ProgressEvent(bytes_done=self.bytes_done, bytes_total=expected_total))


def _iter_response(response: httpx.Response) -> Iterator[bytes]:
    """Yield network chunks, turning httpx stream errors into retryable errors."""
    try:
        yield from response.iter_bytes()
    except httpx.HTTPError as exc:
        raise _RetryableError(f"传输中断：{exc}") from exc


def _content_type(response: httpx.Response) -> str:
    """Return the response media type without parameters."""
    return response.headers.get("content-type", "").split(";", 1)[0].strip().lower()


def _prepend(prefix: bytes, chunks: Iterator[bytes]) -> Iterator[bytes]:
    """Yield ``prefix`` (when non-empty) followed by ``chunks``."""
    if prefix:
        yield prefix
    yield from chunks


def _slice_chunks(chunks: Iterable[bytes], skip: int, take: int | None) -> Iterator[bytes]:
    """Yield chunk bytes after dropping ``skip`` bytes, then at most ``take``."""
    position = 0
    remaining = take
    for chunk in chunks:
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
            if remaining <= 0:
                return
            if len(data) >= remaining:
                yield data[:remaining]
                return
            remaining -= len(data)
        yield data


def _iter_payload(chunks: Iterable[bytes], skip: int, take: int | None, chunk_size: int) -> Iterator[bytes]:
    """Yield body bytes as they arrive, dropping the first ``skip``.

    ``take`` caps how many bytes are wanted. ``chunk_size`` is retained for
    callers (and tests), but the response is deliberately not regrouped into
    fixed-size chunks: httpx buffers an incomplete group and drops it when a
    server cuts the connection mid-body. Writing every network chunk means the
    next Range request can resume from the bytes that actually reached disk.
    """
    del chunk_size
    yield from _slice_chunks(chunks, skip, take)


def _is_aes128_segment(segment: Segment) -> bool:
    """Return whether whole-segment AES-128 decryption applies to ``segment``.

    HLS parsing stores the key method in ``extra['encryption']``; only
    ``AES-128`` is whole-segment AES-CBC. Segments built by older callers with
    only ``key_uri`` keep the historical decryption behaviour.
    """
    if not segment.key_uri:
        return False
    method = segment.extra.get("encryption")
    return method == "AES-128" or method is None


def _plaintext_complete(target: Path, cipher_length: int | None) -> bool:
    """Return whether ``target`` is a complete decrypted AES-128 segment.

    Decryption writes the plaintext atomically. A pre-existing ciphertext (or
    partial file) is rejected by its length relative to the ciphertext range
    and by the TS/fMP4 container sniff, so it is re-downloaded instead of being
    wrongly skipped.
    """
    try:
        size = target.stat().st_size
    except OSError:
        return False
    if size <= 0:
        return False
    if cipher_length is not None and not cipher_length - _AES_BLOCK_SIZE <= size < cipher_length:
        return False
    try:
        with target.open("rb") as fh:
            prefix = fh.read(8)
    except OSError:
        return False
    return looks_like_plaintext(prefix)


def _content_range_total(value: str | None) -> int | None:
    """``Content-Range: bytes */1234`` → 1234 (only used on 416 responses)."""
    if not value or "*/" not in value:
        return None
    spec = value.split("*/", 1)[1].strip()
    return int(spec) if spec.isdigit() else None


def _parse_content_range(value: str) -> tuple[int, int, int | None] | None:
    """Parse ``bytes start-end/total``; ``None`` for malformed/unsatisfied ranges."""
    unit, separator, span = value.strip().partition(" ")
    if not separator or unit.lower() != "bytes" or "/" not in span or "-" not in span:
        return None
    bounds, _, total_raw = span.partition("/")
    start_raw, _, end_raw = bounds.partition("-")
    if not (start_raw.isdigit() and end_raw.isdigit()):
        return None
    start, end = int(start_raw), int(end_raw)
    if start > end:
        return None
    total: int | None = None
    if total_raw != "*":
        if not total_raw.isdigit():
            return None
        total = int(total_raw)
        if end >= total:
            return None
    return start, end, total


def _check_partial_response(  # noqa: C901, PLR0912, PLR0913 - distinct response bounds
    response: httpx.Response,
    request_start: int,
    request_end: int | None,
    expected_total: int | None,
    byte_range: tuple[int, int] | None,
    *,
    have: int = 0,
) -> int:
    """Validate a 206 and return the maximum number of body bytes to write.

    A missing ``Content-Range`` is tolerated only when the body can still be
    bounded by the requested range, the remaining expected size, or a finite
    ``Content-Length``; otherwise the non-compliant response is rejected
    instead of allowing an unbounded body to be written.
    """
    raw = response.headers.get("content-range")
    remaining = None if expected_total is None else max(0, expected_total - have)
    if raw is None:
        if request_end is not None:
            limit = request_end - request_start + 1
        elif remaining is not None:
            limit = remaining
        else:
            declared = response.headers.get("content-length")
            if declared is None or not declared.isdigit():
                raise _RetryableError("206 响应缺少 Content-Range，无法确认响应范围")
            limit = int(declared)
        if remaining is not None:
            limit = min(limit, remaining)
        if limit <= 0:
            raise _RetryableError("206 响应没有可写入的数据范围")
        return limit
    parsed = _parse_content_range(raw)
    if parsed is None:
        raise _RetryableError(f"服务器返回了无效的 Content-Range：{raw!r}")
    start, end, total = parsed
    if start != request_start:
        # Appending a response that starts elsewhere duplicates or corrupts
        # bytes. Drop the partial file and ask for the object from scratch.
        raise _RestartError(f"服务器的续传起点不一致：请求 {request_start}，返回 {start}（{raw}）")
    if request_end is not None and end > request_end:
        raise _RestartError(f"服务器返回的范围超出请求：{raw}")
    if byte_range is None and expected_total is not None and total is not None and total != expected_total:
        raise _RestartError(f"服务器返回的总长度 {total} 与预期的 {expected_total} 不一致")
    declared = response.headers.get("content-length")
    if declared is not None and declared.isdigit() and int(declared) != end - start + 1:
        raise _RetryableError(f"206 响应的 Content-Length 与 Content-Range 不一致：{raw}")
    limit = end - start + 1
    if remaining is not None:
        limit = min(limit, remaining)
    return limit


def _range_length(byte_range: tuple[int, int]) -> int:
    return byte_range[1] - byte_range[0] + 1


def _range_headers(
    request_start: int,
    request_end: int | None,
    byte_range: tuple[int, int] | None,
) -> dict[str, str]:
    """Build the Range header when resuming or slicing a ranged segment."""
    if request_start <= 0 and byte_range is None:
        return {}
    suffix = str(request_end) if request_end is not None else ""
    return {"Range": f"bytes={request_start}-{suffix}"}


def _plan_transfer(
    status: int,
    have: int,
    byte_range: tuple[int, int] | None,
    url: str,
    *,
    partial_limit: int | None = None,
) -> _Transfer:
    """Decide how the body of a response must be written into the part file."""
    if status in RETRYABLE_STATUS:
        raise _RetryableError(f"HTTP {status}")
    if status >= _HTTP_ERROR_THRESHOLD:
        raise DownloadError(f"HTTP {status}", url=url, status=status)
    if status == _HTTP_PARTIAL_CONTENT:
        return _Transfer(
            mode="ab" if have else "wb",
            take=partial_limit,
            resumed=have or 0,
        )
    if status == _HTTP_OK:
        if byte_range is None:
            # Plain request, or Range ignored: the body starts at 0.
            return _Transfer(mode="wb")
        if have:
            # A partial file cannot be resumed, but the whole body is here:
            # drop the part and slice from the base offset.
            raise _RestartError("服务器不支持 Range，无法续传")
        return _Transfer(mode="wb", skip=byte_range[0], take=_range_length(byte_range))
    # 2xx oddities (204 etc.) carry no body.
    raise DownloadError(f"意外的响应状态 HTTP {status}", url=url, status=status)


def _progress_total(
    expected_total: int | None,
    status: int,
    byte_range: tuple[int, int] | None,
    response: httpx.Response,
) -> int | None:
    """Use Content-Length as the progress total when no size is known up front."""
    if expected_total is not None:
        return expected_total
    if status == _HTTP_OK and byte_range is None:
        declared = response.headers.get("content-length")
        if declared and declared.isdigit():
            return int(declared)
    return None


def _satisfied_part(response: httpx.Response, have: int) -> bool:
    """Return whether a 416 response says the part already holds the whole segment."""
    total = _content_range_total(response.headers.get("content-range"))
    return bool(have and total is not None and have == total)


def _check_destination(
    dest: Path,
    part: Path,
    expected_total: int | None,
    *,
    use_resume: bool,
) -> DownloadResult | None:
    """Return the finished result when ``dest`` is whole, else clear stale output."""
    if dest.exists():
        size = dest.stat().st_size
        if size > 0 and (expected_total is None or size == expected_total):
            return DownloadResult(dest, size, already_complete=True)
        # Empty or wrong-sized destination is stale: start over.
        unlink_with_retry(dest)
    if expected_total is not None and part.exists() and part.stat().st_size > expected_total:
        # A leftover longer than the target can never be resumed to the exact
        # expected size; keeping it would make every retry fail verification.
        unlink_with_retry(part)
    if not use_resume and part.exists():
        unlink_with_retry(part)
    return None


def _verified_size(part: Path, expected_total: int | None, url: str, attempts: int) -> int:
    """Return the size of ``part``, raising when the transfer is short or empty."""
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
    return size


def _extension(url: str) -> str:
    return url_path_extension(url) or ".bin"


def _segment_error(exc: Exception) -> str:
    """One bad segment must not abort the other 2000; keep the message readable."""
    if isinstance(exc, (DownloadError, DecryptError)):
        return str(exc)
    return f"写入文件失败（被杀软、同步盘或另一个下载进程占用？）：{exc}"


def _segment_name(segment: Segment) -> str:
    return f"{segment.idx:05d}{_extension(segment.url)}"
