"""Task pipeline: discovered media → downloaded, merged, verified local file.

The pipeline is the only place that mutates task status, so every state change
is paired with a persisted log line and survives a crash (status + on-disk files
are enough to resume: existing complete segment files are skipped).
"""

import contextlib
import logging
import os
import re
import shutil
import threading
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import IO, TYPE_CHECKING
from urllib.parse import urlsplit

from ..config import MERGE_EXTRA_ARGS, MERGE_TIMEOUT, Settings
from ..models import (
    MediaKind,
    MediaTask,
    Segment,
    TaskStatus,
    human_duration,
    human_size,
)
from .client import Downloader, DownloadError, SegmentResult, _CancelledError
from .ffmpeg import (
    FFmpegError,
    FFprobeUnavailableError,
    MediaInfo,
    concat_demuxer,
    find_ffmpeg,
    join_fragments,
    mux,
    probe,
    remux,
)
from .fsutil import replace_with_retry

if TYPE_CHECKING:
    from ..store import Store
    from .progress import ProgressCallback

logger = logging.getLogger("vcatcher.pipeline")

_ILLEGAL = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_LEVELS = {"INFO": logging.INFO, "WARNING": logging.WARNING, "ERROR": logging.ERROR}
LogCallback = Callable[[str, str], None]

# Signed URLs, hotlink protection, per-session CDN tokens and rate limiting all
# surface as 401/403, so the message must not claim a single cause.
_ACCESS_HINT = (
    "（HTTP {status}：服务器拒绝了请求。常见原因：链接或令牌已过期、站点校验防盗链、"
    "关闭浏览器后会话失效，或请求过快被限速。已下载的分片会跳过，可先重试同一任务；"
    "仍失败再重新运行 vcatcher capture 打开该页面。）"
)


def _access_hint(statuses: Iterable[int | None]) -> str:
    denied = sorted({status for status in statuses if status in (401, 403)})
    if not denied:
        return ""
    return _ACCESS_HINT.format(status="/".join(str(status) for status in denied))


class PipelineError(RuntimeError):
    """The task could not be completed; the message is user-facing."""


# Two runs of the same task would write the same segment files and make the
# final ``.part`` rename fail with WinError 32 (or worse, mix two producers).
_ACTIVE: set[str] = set()
_ACTIVE_LOCK = threading.Lock()

if os.name == "nt":  # pragma: no cover - platform specific
    import msvcrt

    def _lock_file(handle: IO[bytes]) -> None:
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)

    def _unlock_file(handle: IO[bytes]) -> None:
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)

else:  # pragma: no cover - platform specific
    import fcntl

    def _lock_file(handle: IO[bytes]) -> None:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

    def _unlock_file(handle: IO[bytes]) -> None:
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


@contextlib.contextmanager
def _task_lock(task_id: str, lock_dir: Path) -> Iterable[None]:
    """Exclusive per-task lock: one downloader per task, threads and processes."""
    with _ACTIVE_LOCK:
        if task_id in _ACTIVE:
            raise PipelineError(f"任务 {task_id} 正在下载中（同一进程内已有下载线程）")
        _ACTIVE.add(task_id)
    handle: IO[bytes] | None = None
    try:
        lock_dir.mkdir(parents=True, exist_ok=True)
        handle = (lock_dir / f"{task_id}.lock").open("a+b")
        try:
            _lock_file(handle)
        except OSError:
            raise PipelineError(f"任务 {task_id} 正在下载中（另一个进程正在写入）") from None
        yield
    finally:
        if handle is not None:
            with contextlib.suppress(OSError):
                _unlock_file(handle)
            handle.close()
        with _ACTIVE_LOCK:
            _ACTIVE.discard(task_id)


def recover_interrupted_tasks(store: Store, settings: Settings) -> list[str]:
    """Make tasks left downloading by a dead process resumable again.

    The per-task lock is the source of truth: if it can be acquired, no live
    process is still writing that task. A kill or power loss otherwise leaves
    the row in DOWNLOADING/MERGING forever, blocking delete and auto retry.
    """
    recovered: list[str] = []
    for status in (TaskStatus.DOWNLOADING, TaskStatus.MERGING):
        for task in store.list_tasks(status=status, limit=100_000):
            try:
                with _task_lock(task.id, settings.home / "locks"):
                    message = "上次下载被中断，已恢复为可续传"
                    store.update_status(task.id, TaskStatus.READY, error=message)
                    store.add_log(task.id, message, "WARNING")
                    recovered.append(task.id)
            except PipelineError:
                continue  # genuinely being written by another live process/thread
    return recovered


@dataclass(slots=True)
class PipelineOutcome:
    """What one pipeline run produced."""

    task: MediaTask
    output: Path | None
    bytes: int = 0
    segments: SegmentResult | None = None
    work_dir: Path | None = None
    already_done: bool = False


@dataclass(slots=True)
class _TrackPlan:
    """Downloadable segments of one track plus its decryption/init context."""

    segments: list[Segment]
    init: Segment | None = None
    decrypt: bool = False
    sequence_base: int | None = None


@dataclass(slots=True)
class _DownloadedTrack:
    """Aggregated result plus each init-group's own downloaded files."""

    result: SegmentResult
    groups: list[tuple[Segment | None, SegmentResult]]
    segments: list[Segment]


def _needs_concat_demuxer(segments: Iterable[Segment]) -> bool:
    """Return whether any segment resets PTS, which the concat demuxer fixes."""
    return any(segment.extra.get("discontinuity") for segment in segments)


# MSE pages (Bilibili and friends) never expose an MPD; each DASH representation
# arrives as its own URL named ``<resource>-1-<quality>.m4s``. Dropping the
# trailing quality group yields the key that ties one media's tracks together.
_TRACK_NAME_RE = re.compile(r"^(?P<stem>.+)-(?P<quality>\d+)(?P<ext>\.[A-Za-z0-9]+)$")


def _track_key(url: str) -> tuple[str, str] | None:
    """``(stem, quality)`` for a per-track media URL, or ``None`` when unnamed."""
    name = urlsplit(url).path.rsplit("/", 1)[-1]
    match = _TRACK_NAME_RE.match(name)
    if not match:
        return None
    return match.group("stem"), match.group("quality")


def _durations_match(first: float | None, second: float | None) -> bool:
    """Return whether a companion track covers the same media, allowing rounding."""
    if not first or not second:
        return True
    return abs(first - second) <= max(2.0, 0.02 * max(first, second))


def _safe_filename(raw: str, *, fallback: str = "video", limit: int = 80) -> str:
    cleaned = _ILLEGAL.sub(" ", raw or "")
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .")
    if not cleaned:
        return fallback
    if len(cleaned) > limit:
        cleaned = cleaned[:limit].rstrip(" .")
    return cleaned or fallback


class TaskPipeline:
    """Download and merge one task, keeping the database in sync."""

    def __init__(
        self,
        store: Store,
        settings: Settings,
        *,
        on_progress: ProgressCallback | None = None,
        on_log: LogCallback | None = None,
    ) -> None:
        """Initialize the pipeline with the store, settings and optional callbacks."""
        self.store = store
        self.settings = settings
        self.on_progress = on_progress
        self.on_log = on_log
        #: The downloader of the run in progress, so a caller can cancel it.
        self._current: Downloader | None = None

    def cancel(self) -> None:
        """Ask the running download to stop at the next chunk boundary."""
        current = self._current
        if current is not None:
            current.cancel()

    def run(
        self,
        task: MediaTask,
        *,
        force: bool = False,
        output_dir: Path | None = None,
        keep_segments: bool | None = None,
    ) -> PipelineOutcome:
        """Run the pipeline for one task and return what it produced."""
        self._guard_downloadable(task)
        with _task_lock(task.id, self.settings.home / "locks"):
            return self._run(task, force=force, output_dir=output_dir, keep_segments=keep_segments)

    def _run(
        self,
        task: MediaTask,
        *,
        force: bool,
        output_dir: Path | None,
        keep_segments: bool | None,
    ) -> PipelineOutcome:
        target_dir = Path(output_dir) if output_dir else self.settings.output_dir
        target_dir.mkdir(parents=True, exist_ok=True)
        keep = self.settings.general.keep_segments if keep_segments is None else keep_segments

        if not force and task.status is TaskStatus.COMPLETED and task.output_path:
            existing = Path(task.output_path)
            if existing.exists() and existing.stat().st_size > 0:
                self._log(task, "任务已完成，跳过（--force 可重新下载）")
                return PipelineOutcome(task, existing, existing.stat().st_size, already_done=True)

        work_dir = self.settings.work_dir / task.id
        if force:
            shutil.rmtree(work_dir, ignore_errors=True)

        self._set_status(task, TaskStatus.DOWNLOADING, "")
        try:
            if task.is_playlist:
                outcome = self._run_playlist(task, target_dir, work_dir, keep)
            else:
                outcome = self._run_file(task, target_dir, work_dir, keep, force)
        except (DownloadError, FFmpegError, PipelineError, OSError) as exc:
            message = str(exc)
            task.status = TaskStatus.FAILED
            task.error = message
            self.store.update_status(task.id, TaskStatus.FAILED, error=message)
            self._log(task, f"失败：{message}", "ERROR")
            raise PipelineError(message) from exc
        except _CancelledError:
            # Interrupted on purpose: keep the task resumable instead of failed.
            task.status = TaskStatus.READY
            task.error = "已中断，可续传"
            self.store.update_status(task.id, TaskStatus.READY, error=task.error)
            self._log(task, task.error, "WARNING")
            raise PipelineError(task.error) from None
        except Exception as exc:
            # A bug or an unclassified dependency error must not leave the task
            # stuck in "downloading" forever. Persist a failed state first.
            message = f"内部错误（{type(exc).__name__}）：{exc}"
            logger.exception("pipeline crashed for %s", task.id)
            task.status = TaskStatus.FAILED
            task.error = message
            self.store.update_status(task.id, TaskStatus.FAILED, error=message)
            self._log(task, f"失败：{message}", "ERROR")
            raise PipelineError(message) from exc

        task.status = TaskStatus.COMPLETED
        task.error = ""
        task.output_path = str(outcome.output) if outcome.output else ""
        if outcome.output is not None and outcome.output.exists():
            task.size_bytes = outcome.output.stat().st_size
        self.store.save_task(task)
        self._log(task, f"完成：{outcome.output}（{human_size(outcome.bytes)}）")
        return outcome

    def _run_file(
        self,
        task: MediaTask,
        target_dir: Path,
        work_dir: Path,
        keep: bool,
        force: bool,
    ) -> PipelineOutcome:
        target = self._output_path(task, target_dir)
        if force and target.exists():
            target.unlink()

        with self._downloader(task) as downloader:
            try:
                result = downloader.download_file(task.url, target)
            except DownloadError as exc:
                raise PipelineError(str(exc) + _access_hint([exc.status])) from exc

        self._log(task, f"已下载 {human_size(result.bytes_written)}")

        # A single URL can hold only one track. On MSE pages the matching track
        # lives in a sibling task; fold it in instead of shipping a silent video
        # (or a bare audio file).
        info = None
        exe = ""
        try:
            exe = find_ffmpeg(self.settings.ffmpeg.path)
            info = probe(exe, target)
        except FFmpegError as exc:
            self._log(task, f"跳过轨道校验（{exc}）", "WARNING")
        if info is not None:
            merged = self._complete_tracks(task, target, info, exe, work_dir)
            if merged is not None:
                target = merged

        if not keep:
            shutil.rmtree(work_dir, ignore_errors=True)
        self._verify(task, target)
        size = target.stat().st_size if target.exists() else result.bytes_written
        return PipelineOutcome(task, target, size)

    def _complete_tracks(
        self,
        task: MediaTask,
        target: Path,
        info: MediaInfo,
        exe: str,
        work_dir: Path,
    ) -> Path | None:
        """Mux the missing track from a sibling task of the same page, if any."""
        want_audio = info.has_video and not info.has_audio
        want_video = info.has_audio and not info.has_video
        if not (want_audio or want_video):
            return None

        candidates = self._companion_candidates(task, want_audio=want_audio)
        if not candidates:
            return None

        work_dir.mkdir(parents=True, exist_ok=True)
        for index, candidate in enumerate(candidates):
            source = self._local_track(candidate)
            try:
                if source is None:
                    source = work_dir / f"companion-{index}{candidate.extension}"
                    with self._downloader(candidate if candidate.headers else task) as downloader:
                        downloader.download_file(candidate.url, source)
                companion = probe(exe, source)
            except (DownloadError, FFmpegError, OSError) as exc:
                self._log(task, f"补轨候选 {candidate.id} 不可用：{exc}", "WARNING")
                continue

            if not self._usable_companion(task, candidate, companion, info, want_audio=want_audio):
                continue

            video, audio = (target, source) if want_audio else (source, target)
            temp = work_dir / f"merged{target.suffix}"
            try:
                merged = self._write_output(exe, video, audio, temp)
            except PipelineError as exc:
                self._log(task, f"补轨合并失败：{exc}", "WARNING")
                continue

            final = target.with_suffix(merged.suffix) if merged.suffix != target.suffix else target
            if final != target and target.exists():
                target.unlink(missing_ok=True)
            replace_with_retry(merged, final)
            self._log(task, f"已补全{'音轨' if want_audio else '视频轨'}：{candidate.url}")
            self._mark_merged(task, candidate, candidates)
            return final
        return None

    def _usable_companion(
        self,
        task: MediaTask,
        candidate: MediaTask,
        companion: MediaInfo,
        info: MediaInfo,
        *,
        want_audio: bool,
    ) -> bool:
        """Check that a companion carries the missing track and covers the same media."""
        wanted = companion.has_audio if want_audio else companion.has_video
        if not wanted:
            return False
        if not _durations_match(info.duration, companion.duration):
            self._log(task, f"补轨候选 {candidate.id} 时长不一致，已忽略", "WARNING")
            return False
        return True

    def _companion_candidates(self, task: MediaTask, *, want_audio: bool) -> list[MediaTask]:
        """Return same-page companions with the same track stem, best first."""
        own = _track_key(task.url)
        if own is None or not task.page_url:
            return []
        stem, _ = own

        scored: list[tuple[tuple[int, int, int, str], MediaTask]] = []
        for other in self.store.tasks_for_page(task.page_url):
            if other.id == task.id or other.kind in {MediaKind.BLOB, MediaKind.HLS, MediaKind.DASH}:
                continue
            if other.extra.get("downloadable") is False or other.extra.get("merged_into"):
                continue
            if not other.url.lower().startswith(("http://", "https://")):
                continue
            key = _track_key(other.url)
            if key is None or key[0] != stem:
                continue
            media = other.extra.get("media_info")
            known = isinstance(media, dict) and bool(
                media.get("audio_codec") if want_audio else media.get("video_codec")
            )
            # Prefer a candidate whose codecs we already know, then one already on
            # disk, then the smaller file (audio), then a stable id.
            done = other.status is TaskStatus.COMPLETED and self._local_track(other) is not None
            score = (0 if known else 1, 0 if done else 1, self._track_size(other), other.id)
            scored.append((score, other))

        scored.sort(key=lambda item: item[0])
        return [other for _, other in scored[:3]]

    @staticmethod
    def _local_track(candidate: MediaTask) -> Path | None:
        if candidate.status is not TaskStatus.COMPLETED or not candidate.output_path:
            return None
        path = Path(candidate.output_path)
        return path if path.is_file() and path.stat().st_size > 0 else None

    def _track_size(self, candidate: MediaTask) -> int:
        if candidate.size_bytes:
            return candidate.size_bytes
        local = self._local_track(candidate)
        return local.stat().st_size if local is not None else 0

    def _mark_merged(self, task: MediaTask, used: MediaTask, candidates: list[MediaTask]) -> None:
        """Record that a sibling track is now part of ``task``'s output."""
        used_key = _track_key(used.url)
        used_size = self._track_size(used)
        merged = [used]
        for other in candidates:
            if other.id == used.id:
                continue
            key = _track_key(other.url)
            if key != used_key:
                continue
            # Same quality number and size is the same resource on another CDN.
            other_size = self._track_size(other)
            if used_size and other_size and other_size != used_size:
                continue
            merged.append(other)

        for other in merged:
            other.extra["merged_into"] = task.id
            if other.status in {TaskStatus.READY, TaskStatus.DISCOVERED}:
                other.status = TaskStatus.SKIPPED
                other.error = f"同一媒体轨已并入任务 {task.id}"
            self.store.save_task(other)
            self.store.add_log(other.id, f"已并入任务 {task.id}", "INFO")

    def _run_playlist(self, task: MediaTask, target_dir: Path, work_dir: Path, keep: bool) -> PipelineOutcome:
        if not task.segments:
            raise PipelineError(task.extra.get("enrich_error") or "该播放列表还没有解析出分片，请重新捕获")

        exe = find_ffmpeg(self.settings.ffmpeg.path)
        video_plan = self._video_plan(task)
        self._log(task, f"开始下载 {len(task.segments)} 个分片")

        if video_plan.decrypt:
            self._log(task, "分片使用 AES-128 加密，下载后自动解密")

        with self._downloader(task) as downloader:
            downloaded_video = self._download_track(downloader, video_plan, work_dir / "video")
        video = downloaded_video.result
        if not video.ok:
            preview = "；".join(video.errors[:3])
            raise PipelineError(
                f"{video.failed}/{len(task.segments)} 个分片下载失败：{preview}"
                + _access_hint(video.statuses)
            )
        self._log(
            task,
            f"分片完成：新下载 {video.completed}，跳过 {video.skipped}，"
            f"共 {human_size(video.bytes_written)}"
            + (f"（解密 {video.decrypted}）" if video.decrypted else ""),
        )

        audio_plan = self._audio_plan(task)
        audio_file: Path | None = None
        if audio_plan is not None:
            self._set_status(task, TaskStatus.MERGING, "")
            self._log(task, f"下载音轨 {len(audio_plan.segments)} 个分片")
            with self._downloader(task) as downloader:
                downloaded_audio = self._download_track(downloader, audio_plan, work_dir / "audio")
            if not downloaded_audio.result.ok:
                preview = "；".join(downloaded_audio.result.errors[:3])
                self._log(task, f"音轨下载失败，将只保留视频轨道：{preview}", "WARNING")
            else:
                audio_file = self._assemble_track(exe, downloaded_audio, work_dir, name="audio")

        target = self._output_path(task, target_dir)
        self._log(task, f"合并中：拼接 {len(video.files)} 个分片，然后 -c copy 写入容器")
        self._set_status(task, TaskStatus.MERGING, "")
        video_file = self._assemble_track(exe, downloaded_video, work_dir, name="video")

        try:
            output = self._write_output(exe, video_file, audio_file, target)
        except PipelineError as exc:
            if video_plan.decrypt or (audio_plan is not None and audio_plan.decrypt):
                raise PipelineError(
                    f"{exc}（分片已按 AES-128 解密，仍无法解析可能是密钥已过期，"
                    "请重新捕获页面再用新任务下载）"
                ) from exc
            raise
        self._verify(task, output)

        if keep:
            remaining_work: Path | None = work_dir
        else:
            shutil.rmtree(work_dir, ignore_errors=True)
            remaining_work = None
        size = output.stat().st_size if output.exists() else 0
        return PipelineOutcome(task, output, size, segments=video, work_dir=remaining_work)

    def _write_output(self, exe: str, video: Path, audio: Path | None, target: Path) -> Path:
        """Write the final container, falling back to MKV if MP4 rejects the codecs."""
        extra = list(MERGE_EXTRA_ARGS)
        timeout = MERGE_TIMEOUT
        attempts = [target]
        if target.suffix.lower() == ".mp4":
            attempts.append(target.with_suffix(".mkv"))

        last_error: Exception | None = None
        for candidate in attempts:
            try:
                if audio is not None:
                    return mux(exe, video, audio, candidate, extra_args=extra, timeout=timeout)
                return remux(exe, video, candidate, extra_args=extra, timeout=timeout)
            except FFmpegError as exc:
                last_error = exc
                logger.info("merge into %s failed: %s", candidate.name, exc)
        raise PipelineError(f"合并失败：{last_error}")

    def _guard_downloadable(self, task: MediaTask) -> None:
        if task.extra.get("downloadable") is False or task.kind is MediaKind.BLOB:
            raise PipelineError(task.error or "该任务没有可直接下载的地址（blob/MSE 流）")
        if not task.url.lower().startswith(("http://", "https://")):
            raise PipelineError(f"不支持下载该地址：{task.url}")

    def _downloader(self, task: MediaTask) -> Downloader:
        from ..capture.proxy import resolve_download_proxy

        downloader = Downloader(
            self.settings.download,
            task.headers,
            on_progress=self.on_progress,
            proxy=resolve_download_proxy(self.settings),
        )
        self._current = downloader
        return downloader

    def _output_path(self, task: MediaTask, target_dir: Path) -> Path:
        base = task.title or str(task.extra.get("variant") or "") or task.id
        stem = _safe_filename(base, fallback=task.id)
        suffix = ".mp4" if task.is_playlist else task.extension
        candidate = target_dir / f"{stem}{suffix}"
        if task.output_path and Path(task.output_path) == candidate:
            return candidate
        if candidate.exists():
            candidate = target_dir / f"{stem}-{task.id}{suffix}"
        return candidate

    @staticmethod
    def _make_init(init_url: object, raw_range: object) -> Segment | None:
        if not init_url:
            return None
        byte_range: tuple[int, int] | None = None
        if isinstance(raw_range, (list, tuple)) and len(raw_range) == 2:  # noqa: PLR2004 - start,end
            try:
                byte_range = (int(raw_range[0]), int(raw_range[1]))
            except TypeError, ValueError:
                byte_range = None
        return Segment(idx=-1, url=str(init_url), byte_range=byte_range)

    @staticmethod
    def _init_segment(task: MediaTask) -> Segment | None:
        return TaskPipeline._make_init(task.extra.get("init_url"), task.extra.get("init_range"))

    @staticmethod
    def _uses_aes128(segments: list[Segment]) -> bool:
        """Return whether any segment uses whole-segment AES-128 (not SAMPLE-AES)."""
        return any(
            segment.key_uri and str(segment.extra.get("encryption") or "").upper() == "AES-128"
            for segment in segments
        )

    @staticmethod
    def _media_sequence(task: MediaTask) -> int | None:
        hls = task.extra.get("hls")
        if isinstance(hls, dict):
            value = hls.get("media_sequence")
            if isinstance(value, int):
                return value
        return None

    @staticmethod
    def _video_plan(task: MediaTask) -> _TrackPlan:
        segments = list(task.segments)
        return _TrackPlan(
            segments=segments,
            init=TaskPipeline._init_segment(task),
            decrypt=TaskPipeline._uses_aes128(segments),
            sequence_base=TaskPipeline._media_sequence(task),
        )

    @staticmethod
    def _audio_plan(task: MediaTask) -> _TrackPlan | None:
        audio = task.extra.get("audio")
        if not isinstance(audio, dict):
            return None
        segments: list[Segment] = []
        for index, item in enumerate(audio.get("segments") or []):
            if isinstance(item, str):
                if item:
                    segments.append(Segment(idx=index, url=item))
            elif isinstance(item, dict):
                try:
                    segment = Segment.from_dict(item)
                except KeyError, TypeError, ValueError:
                    continue
                if segment.url:
                    segments.append(segment)
        if not segments:
            return None
        sequence = audio.get("media_sequence")
        if not isinstance(sequence, int) or isinstance(sequence, bool):
            hls = audio.get("hls")
            sequence = hls.get("media_sequence") if isinstance(hls, dict) else None
        return _TrackPlan(
            segments=segments,
            init=TaskPipeline._make_init(audio.get("init_url"), audio.get("init_range")),
            decrypt=TaskPipeline._uses_aes128(segments),
            sequence_base=sequence if isinstance(sequence, int) and not isinstance(sequence, bool) else None,
        )

    @staticmethod
    def _init_groups(
        segments: list[Segment], fallback_init: Segment | None
    ) -> list[tuple[Segment | None, list[Segment]]]:
        """Bind each segment to its own map; split at resets so every group is complete."""
        resolved: list[tuple[Segment, Segment | None]] = []
        for segment in segments:
            if segment.init_url:
                init = Segment(idx=-1, url=segment.init_url, byte_range=segment.init_range)
            else:
                init = fallback_init
            resolved.append((segment, init))
        if not any(init is not None for _, init in resolved):
            return [(None, list(segments))]

        groups: list[tuple[Segment | None, list[Segment]]] = []
        current_init: Segment | None = None
        current: list[Segment] = []
        current_key: tuple[str, tuple[int, int] | None] | None = None
        for index, (segment, init) in enumerate(resolved):
            key = (init.url, init.byte_range) if init is not None else None
            reset = bool(segment.extra.get("discontinuity")) and index > 0
            if current and (key != current_key or reset):
                groups.append((current_init, current))
                current = []
            if not current:
                current_init, current_key = init, key
            current.append(segment)
        if current:
            groups.append((current_init, current))
        return groups

    def _download_track(self, downloader: Downloader, plan: _TrackPlan, dest_dir: Path) -> _DownloadedTrack:
        """Download each init group separately, keeping init files from colliding."""
        groups = self._init_groups(plan.segments, plan.init)
        total = SegmentResult()
        downloaded: list[tuple[Segment | None, SegmentResult]] = []
        for index, (init, segments) in enumerate(groups):
            group_dir = dest_dir if len(groups) == 1 else dest_dir / f"part-{index:04d}"
            result = downloader.download_segments(
                segments,
                group_dir,
                init=init,
                on_progress=self.on_progress,
                decrypt=plan.decrypt,
                sequence_base=plan.sequence_base,
            )
            downloaded.append((init, result))
            total.files.extend(result.files)
            total.completed += result.completed
            total.skipped += result.skipped
            total.failed += result.failed
            total.bytes_written += result.bytes_written
            total.decrypted += result.decrypted
            total.errors.extend(result.errors)
            total.statuses.update(result.statuses)
        return _DownloadedTrack(total, downloaded, list(plan.segments))

    def _assemble_track(self, exe: str, downloaded: _DownloadedTrack, work_dir: Path, *, name: str) -> Path:
        """Join fragments, prepending each group's own init and switching at maps."""
        groups = downloaded.groups
        if any(init is not None for init, _ in groups):
            parts: list[Path] = []
            multiple = len(groups) > 1
            for index, (init, result) in enumerate(groups):
                if init is None:
                    parts.extend(result.files)
                    continue
                part_name = f"{name}-part-{index}" if multiple else name
                parts.append(join_fragments(result.files, work_dir, name=part_name))
            if len(parts) == 1:
                return parts[0]
            return concat_demuxer(exe, parts, work_dir / f"{name}.ts")

        raw_files = [path for _, result in groups for path in result.files]
        if _needs_concat_demuxer(downloaded.segments):
            return concat_demuxer(exe, raw_files, work_dir / f"{name}.ts")
        return join_fragments(raw_files, work_dir, name=name)

    def _set_status(self, task: MediaTask, status: TaskStatus, error: str) -> None:
        task.status = status
        task.error = error
        self.store.update_status(task.id, status, error=error)

    def _verify(self, task: MediaTask, path: Path) -> None:
        if not path.exists() or path.stat().st_size == 0:
            raise PipelineError(f"输出文件为空：{path}")
        try:
            exe = find_ffmpeg(self.settings.ffmpeg.path)
        except FFmpegError as exc:
            self._log(task, f"跳过校验（{exc}）", "WARNING")
            return
        try:
            info = probe(exe, path)
        except FFprobeUnavailableError as exc:
            self._log(task, f"跳过校验（{exc}）", "WARNING")
            return
        except FFmpegError as exc:
            # ffprobe exists and ran: a parse failure means the file is not
            # playable media (for example an HTML error page saved as .mp4).
            raise PipelineError(f"输出文件校验失败：{exc}") from exc
        task.extra["media_info"] = {
            "duration": info.duration,
            "video_codec": info.video_codec,
            "audio_codec": info.audio_codec,
            "width": info.width,
            "height": info.height,
            "size": info.size,
        }
        if info.duration:
            self._log(
                task,
                f"校验通过：{human_duration(info.duration)}"
                + (f" · {info.width}x{info.height}" if info.width else "")
                + ("" if info.has_audio else " · 无音轨"),
            )
            hls = task.extra.get("hls")
            is_live = bool(task.extra.get("live")) or (isinstance(hls, dict) and hls.get("end_list") is False)
            expected = task.effective_duration
            if (
                not is_live
                and expected
                and info.duration < expected
                and not _durations_match(expected, info.duration)
            ):
                # Defensive only: failed segments already fail the batch. This
                # catches a bad/short segment that was accepted as successful.
                self._log(
                    task,
                    f"校验警告：成品时长 {human_duration(info.duration)} 明显短于预期 "
                    f"{human_duration(expected)}，可能有坏段或被跳过的内容",
                    "WARNING",
                )

    def _log(self, task: MediaTask, message: str, level: str = "INFO") -> None:
        level_no = _LEVELS.get(level, logging.INFO)
        if self.on_log is not None and level_no == logging.INFO:
            # The caller renders INFO lines itself; avoid printing them twice.
            level_no = logging.DEBUG
        logger.log(level_no, "%s: %s", task.id, message)
        try:
            self.store.add_log(task.id, message, level)
        except Exception:
            logger.debug("failed to persist log for %s", task.id, exc_info=True)
        if self.on_log is not None:
            with contextlib.suppress(Exception):
                self.on_log(level, message)
