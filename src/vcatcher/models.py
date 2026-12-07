"""Domain models: media kinds, task states and serialisable task records."""

import hashlib
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

# File extensions used when saving a task ("original extension" requirement).
KIND_EXTENSIONS: dict[str, str] = {
    "mp4": ".mp4",
    "webm": ".webm",
    "flv": ".flv",
    "ts": ".ts",
    "hls": ".mp4",
    "dash": ".mp4",
    "audio": ".m4a",
    "blob": ".mp4",
    "other": ".bin",
}


class MediaKind(StrEnum):
    MP4 = "mp4"
    WEBM = "webm"
    FLV = "flv"
    TS = "ts"
    HLS = "hls"
    DASH = "dash"
    AUDIO = "audio"
    BLOB = "blob"
    OTHER = "other"


class TaskStatus(StrEnum):
    DISCOVERED = "discovered"
    READY = "ready"
    DOWNLOADING = "downloading"
    MERGING = "merging"
    COMPLETED = "completed"
    FAILED = "failed"
    SKIPPED = "skipped"


# Statuses during which work directories must never be cleaned up.
ACTIVE_STATUSES = {TaskStatus.DOWNLOADING, TaskStatus.MERGING}


def utcnow() -> str:
    """ISO-8601 UTC timestamp with second precision (stable for sorting)."""
    return datetime.now(UTC).isoformat(timespec="seconds")


def make_task_id(url: str) -> str:
    """Deterministic short id: the same URL always maps to the same task."""
    return hashlib.sha1(url.encode("utf-8")).hexdigest()[:10]


@dataclass(slots=True)
class Segment:
    """One media fragment (HLS/DASH segment or byte range).

    ``byte_range`` is ``(start, end_inclusive)`` so it maps directly onto an
    HTTP ``Range: bytes=start-end`` header.
    """

    idx: int
    url: str
    duration: float | None = None
    byte_range: tuple[int, int] | None = None
    key_uri: str | None = None
    iv: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {"idx": self.idx, "url": self.url}
        if self.duration is not None:
            data["duration"] = self.duration
        if self.byte_range is not None:
            data["byte_range"] = list(self.byte_range)
        if self.key_uri is not None:
            data["key_uri"] = self.key_uri
        if self.iv is not None:
            data["iv"] = self.iv
        if self.extra:
            data["extra"] = self.extra
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Segment:
        byte_range = data.get("byte_range")
        return cls(
            idx=int(data["idx"]),
            url=str(data["url"]),
            duration=float(data["duration"]) if data.get("duration") is not None else None,
            byte_range=(int(byte_range[0]), int(byte_range[1])) if byte_range else None,
            key_uri=data.get("key_uri"),
            iv=data.get("iv"),
            extra=dict(data.get("extra") or {}),
        )


@dataclass
class MediaTask:
    """A discovered media resource plus everything needed to archive it."""

    id: str
    url: str
    kind: MediaKind
    status: TaskStatus = TaskStatus.DISCOVERED
    mime: str = ""
    page_url: str = ""
    title: str = ""
    size_bytes: int | None = None
    # Where the hint came from: cdp | mse | blob | page | proxy
    source: str = "cdp"
    headers: dict[str, str] = field(default_factory=dict)
    cookies: dict[str, str] = field(default_factory=dict)
    segments: list[Segment] = field(default_factory=list)
    output_path: str = ""
    error: str = ""
    extra: dict[str, Any] = field(default_factory=dict)
    created_at: str = field(default_factory=utcnow)
    updated_at: str = field(default_factory=utcnow)

    @classmethod
    def create(cls, url: str, kind: MediaKind, **kwargs: Any) -> MediaTask:
        return cls(id=make_task_id(url), url=url, kind=kind, **kwargs)

    @property
    def extension(self) -> str:
        return KIND_EXTENSIONS.get(self.kind.value, ".bin")

    @property
    def segment_count(self) -> int:
        return len(self.segments)

    @property
    def duration_seconds(self) -> float | None:
        total = sum(s.duration for s in self.segments if s.duration)
        return round(total, 3) if total > 0 else None

    @property
    def is_playlist(self) -> bool:
        return self.kind in {MediaKind.HLS, MediaKind.DASH}

    @property
    def effective_duration(self) -> float | None:
        """Playlist duration, else whatever the page probe measured."""
        if self.duration_seconds:
            return self.duration_seconds
        for key in ("probe_duration", "mse_duration"):
            value = self.extra.get(key)
            if isinstance(value, (int, float)) and value > 0:
                return round(float(value), 3)
        return None

    def touch(self) -> None:
        self.updated_at = utcnow()

    def to_row(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "url": self.url,
            "kind": self.kind.value,
            "status": self.status.value,
            "mime": self.mime,
            "page_url": self.page_url,
            "title": self.title,
            "size_bytes": self.size_bytes,
            "source": self.source,
            "headers": self.headers,
            "cookies": self.cookies,
            "segments": [s.to_dict() for s in self.segments],
            "output_path": self.output_path,
            "error": self.error,
            "extra": self.extra,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_row(cls, row: dict[str, Any]) -> MediaTask:
        return cls(
            id=row["id"],
            url=row["url"],
            kind=MediaKind(row["kind"]),
            status=TaskStatus(row["status"]),
            mime=row.get("mime") or "",
            page_url=row.get("page_url") or "",
            title=row.get("title") or "",
            size_bytes=row.get("size_bytes"),
            source=row.get("source") or "cdp",
            headers=dict(row.get("headers") or {}),
            cookies=dict(row.get("cookies") or {}),
            segments=[Segment.from_dict(s) for s in (row.get("segments") or [])],
            output_path=row.get("output_path") or "",
            error=row.get("error") or "",
            extra=dict(row.get("extra") or {}),
            created_at=row.get("created_at") or utcnow(),
            updated_at=row.get("updated_at") or utcnow(),
        )


def local_time(iso_ts: str, fmt: str = "%Y-%m-%d %H:%M:%S") -> str:
    """Render a stored UTC timestamp in the machine's local timezone."""
    try:
        dt = datetime.fromisoformat(iso_ts)
    except (TypeError, ValueError):
        return iso_ts
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone().strftime(fmt)


def human_size(value: int | None) -> str:
    """Render a byte count compactly for tables."""
    if value is None:
        return "-"
    size = float(value)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if size < 1024 or unit == "TiB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} TiB"


def human_duration(seconds: float | None) -> str:
    if not seconds:
        return "-"
    total = round(seconds)
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"

