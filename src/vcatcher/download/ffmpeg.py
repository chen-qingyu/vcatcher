"""ffmpeg integration: concatenating fragments, remuxing and muxing A/V.

Two join strategies, chosen by container:

* **fragmented MP4** (``.m4s``/``.mp4`` with an init segment) — byte
  concatenation of init + fragments produces a valid file; a later ``-c copy``
  remux adds a proper index so players can seek.
* **MPEG-TS** — the concat *demuxer* handles timestamps and discontinuities
  correctly, so it is preferred over raw byte joining.

Nothing is re-encoded unless the container cannot hold the codecs.
"""

import json
import logging
import os
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

logger = logging.getLogger("vcatcher.ffmpeg")

_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_FRAGMENT_SUFFIXES = {".m4s", ".m4v", ".m4a", ".m4f", ".cmfv", ".cmfa"}
_STDERR_TAIL = 1200


class FFmpegError(RuntimeError):
    """ffmpeg/ffprobe is missing, timed out or exited non-zero."""


class FFprobeUnavailableError(FFmpegError):
    """ffprobe is not installed, so output validation has to be skipped."""


@dataclass(slots=True)
class MediaInfo:
    """What ffprobe reported about one media file."""

    path: Path
    duration: float | None = None
    size: int = 0
    video_codec: str = ""
    audio_codec: str = ""
    width: int = 0
    height: int = 0
    raw: dict = field(default_factory=dict)

    @property
    def has_video(self) -> bool:
        """Return whether the file contains a video stream."""
        return bool(self.video_codec)

    @property
    def has_audio(self) -> bool:
        """Return whether the file contains an audio stream."""
        return bool(self.audio_codec)


def find_ffmpeg(configured: str = "") -> str:
    """Resolve the ffmpeg executable, raising a helpful error when missing."""
    candidate = (configured or "").strip() or shutil.which("ffmpeg") or ""
    if not candidate:
        raise FFmpegError(
            "未找到 ffmpeg。请安装后加入 PATH，或在配置里设置 ffmpeg.path"
            "（`vcatcher config set ffmpeg.path <路径>`）。"
        )
    path = Path(candidate)
    if not path.exists() and shutil.which(candidate) is None:
        raise FFmpegError(f"ffmpeg 路径不存在：{candidate}")
    return candidate


def _find_ffprobe(configured_ffmpeg: str = "") -> str:
    """Locate ffprobe next to ffmpeg (or on PATH)."""
    if configured_ffmpeg:
        sibling = Path(configured_ffmpeg).with_name("ffprobe.exe" if os.name == "nt" else "ffprobe")
        if sibling.exists():
            return str(sibling)
    found = shutil.which("ffprobe")
    if not found:
        raise FFprobeUnavailableError("未找到 ffprobe（通常与 ffmpeg 一起安装）")
    return found


def _run_ffmpeg(
    exe: str,
    args: list[str],
    *,
    timeout: float = 3600.0,
    cwd: Path | str | None = None,
) -> None:
    """Run ffmpeg, raising :class:`FFmpegError` with the stderr tail on failure."""
    command = [exe, "-hide_banner", "-nostdin", "-loglevel", "error", *args]
    logger.debug("ffmpeg %s", " ".join(args))
    try:
        completed = subprocess.run(  # noqa: S603 - local executable, fixed args
            command,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            creationflags=_CREATE_NO_WINDOW,
            cwd=str(cwd) if cwd is not None else None,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise FFmpegError(f"ffmpeg 超时（{timeout:.0f}s）") from exc
    except OSError as exc:
        raise FFmpegError(f"无法执行 ffmpeg：{exc}") from exc

    if completed.returncode != 0:
        tail = (completed.stderr or "").strip()[-_STDERR_TAIL:]
        raise FFmpegError(f"ffmpeg 失败（退出码 {completed.returncode}）：{tail}")


def probe(exe: str, path: Path, *, timeout: float = 60.0) -> MediaInfo:
    """Read duration/streams via ffprobe; raises :class:`FFmpegError` on failure."""
    probe_exe = _find_ffprobe(exe)
    command = [
        probe_exe,
        "-v",
        "error",
        "-show_entries",
        "format=duration,size:stream=codec_type,codec_name,width,height",
        "-of",
        "json",
        str(path),
    ]
    try:
        completed = subprocess.run(  # noqa: S603 - local executable, fixed args
            command,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            creationflags=_CREATE_NO_WINDOW,
            check=False,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        raise FFmpegError(f"ffprobe 失败：{exc}") from exc

    if completed.returncode != 0:
        tail = (completed.stderr or "").strip()[-_STDERR_TAIL:]
        raise FFmpegError(f"ffprobe 无法解析 {path.name}：{tail}")

    try:
        payload = json.loads(completed.stdout or "{}")
    except json.JSONDecodeError as exc:
        raise FFmpegError(f"ffprobe 输出无法解析：{exc}") from exc

    fmt = payload.get("format") or {}
    info = MediaInfo(
        path=path,
        duration=_float_or_none(fmt.get("duration")),
        size=int(fmt.get("size") or 0) or (path.stat().st_size if path.exists() else 0),
        raw=payload,
    )
    for stream in payload.get("streams") or []:
        kind = stream.get("codec_type")
        if kind == "video" and not info.video_codec:
            info.video_codec = str(stream.get("codec_name") or "")
            info.width = int(stream.get("width") or 0)
            info.height = int(stream.get("height") or 0)
        elif kind == "audio" and not info.audio_codec:
            info.audio_codec = str(stream.get("codec_name") or "")
    return info


def _concat_bytes(inputs: list[Path], target: Path, *, buffer_size: int = 1 << 20) -> Path:
    """Concatenate files byte-for-byte (correct for fragmented MP4)."""
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("wb") as out:
        for source in inputs:
            with source.open("rb") as fh:
                while True:
                    chunk = fh.read(buffer_size)
                    if not chunk:
                        break
                    out.write(chunk)
    return target


def _write_concat_list(inputs: list[Path], list_path: Path) -> Path:
    """Write an ffmpeg concat-demuxer list, quoting paths safely."""
    list_path.parent.mkdir(parents=True, exist_ok=True)
    lines = ["ffconcat version 1.0"]
    for path in inputs:
        # as_posix() avoids Windows backslashes, which the demuxer treats as escapes.
        escaped = path.resolve().as_posix().replace("'", r"'\''")
        lines.append(f"file '{escaped}'")
    list_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return list_path


def concat_demuxer(exe: str, inputs: list[Path], target: Path, *, timeout: float = 3600.0) -> Path:
    """Join transport streams via the concat demuxer (keeps timestamps sane)."""
    list_path = target.with_suffix(".ffconcat")
    _write_concat_list(inputs, list_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    _run_ffmpeg(
        exe,
        ["-y", "-f", "concat", "-safe", "0", "-i", str(list_path), "-c", "copy", str(target)],
        timeout=timeout,
    )
    return target


def remux(
    exe: str,
    source: Path,
    target: Path,
    *,
    extra_args: list[str] | None = None,
    timeout: float = 3600.0,
) -> Path:
    """Rewrite the container without re-encoding.

    ``+faststart`` is deliberately not used: it rewrites the whole file a second
    time to move the moov atom in front, which only pays off for HTTP streaming.
    """
    target.parent.mkdir(parents=True, exist_ok=True)
    args = ["-y", "-i", str(source), *(extra_args or ["-c", "copy"])]
    args.append(str(target))
    _run_ffmpeg(exe, args, timeout=timeout)
    return target


def mux(  # noqa: PLR0913 - one parameter per ffmpeg operand keeps call sites explicit
    exe: str,
    video: Path,
    audio: Path,
    target: Path,
    *,
    extra_args: list[str] | None = None,
    timeout: float = 3600.0,
) -> Path:
    """Combine separate video and audio tracks into one file."""
    target.parent.mkdir(parents=True, exist_ok=True)
    args = [
        "-y",
        "-i",
        str(video),
        "-i",
        str(audio),
        "-map",
        "0:v:0",
        "-map",
        "1:a:0",
        *(extra_args or ["-c", "copy"]),
        "-shortest",
    ]
    if target.suffix.lower() == ".mp4":
        args.extend(["-movflags", "+faststart"])
    args.append(str(target))
    _run_ffmpeg(exe, args, timeout=timeout)
    return target


def join_fragments(inputs: list[Path], work_dir: Path, *, name: str = "video") -> Path:
    """Join downloaded fragments into one file, choosing a container by input.

    Byte-wise concatenation is valid for both MPEG-TS and fragmented MP4 and is
    several times faster than the concat demuxer on Windows, where spawning one
    open() per segment (thousands of antivirus checks) dominates the runtime.
    """
    if not inputs:
        raise FFmpegError("没有可合并的分片")
    work_dir.mkdir(parents=True, exist_ok=True)
    if _needs_byte_concat(inputs):
        suffix = ".m4a" if name == "audio" else ".mp4"
        return _concat_bytes(inputs, work_dir / f"{name}.frag{suffix}")
    return _concat_bytes(inputs, work_dir / f"{name}.ts")


def _needs_byte_concat(inputs: list[Path]) -> bool:
    """Fragmented MP4 pieces have no container header of their own."""
    return any(item.suffix.lower() in _FRAGMENT_SUFFIXES for item in inputs)


def _float_or_none(raw: object) -> float | None:
    try:
        value = float(raw)  # type: ignore[arg-type]
    except TypeError, ValueError:
        return None
    return value if value > 0 else None
