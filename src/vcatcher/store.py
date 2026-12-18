"""SQLite persistence for media tasks and per-task log lines.

Writers merge fields instead of replacing whole rows. Every task handed out by
the store remembers the snapshot it was loaded from, so ``upsert_task`` and
``save_task`` only apply what that particular object changed and keep fields
another connection wrote meanwhile. The read-merge-write cycle runs inside a
``BEGIN IMMEDIATE`` transaction, which serialises writers across threads and
processes without changing the on-disk schema.
"""

import copy
import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .models import MediaTask, TaskStatus, utcnow

if TYPE_CHECKING:
    from collections.abc import Iterator

_SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
    id          TEXT PRIMARY KEY,
    url         TEXT NOT NULL,
    kind        TEXT NOT NULL,
    status      TEXT NOT NULL,
    mime        TEXT NOT NULL DEFAULT '',
    page_url    TEXT NOT NULL DEFAULT '',
    title       TEXT NOT NULL DEFAULT '',
    size_bytes  INTEGER,
    source      TEXT NOT NULL DEFAULT 'cdp',
    headers     TEXT NOT NULL DEFAULT '{}',
    cookies     TEXT NOT NULL DEFAULT '{}',
    segments    TEXT NOT NULL DEFAULT '[]',
    output_path TEXT NOT NULL DEFAULT '',
    error       TEXT NOT NULL DEFAULT '',
    extra       TEXT NOT NULL DEFAULT '{}',
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_tasks_status  ON tasks(status);
CREATE INDEX IF NOT EXISTS idx_tasks_created ON tasks(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_tasks_url     ON tasks(url);

CREATE TABLE IF NOT EXISTS task_logs (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL,
    ts      TEXT NOT NULL,
    level   TEXT NOT NULL,
    message TEXT NOT NULL,
    FOREIGN KEY (task_id) REFERENCES tasks(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_task_logs_task ON task_logs(task_id, id);
"""

_JSON_FIELDS = ("headers", "cookies", "segments", "extra")

_MISSING = object()
_ACTIVE_STATUSES = {TaskStatus.DOWNLOADING.value, TaskStatus.MERGING.value}
_DISCOVERY_STATUSES = {TaskStatus.DISCOVERED.value, TaskStatus.READY.value}
_SCALAR_FIELDS = ("url", "kind", "mime", "page_url", "title", "source", "segments", "size_bytes")
_MAPPING_FIELDS = ("headers", "cookies", "extra")

_INSERT_TASK = """
INSERT INTO tasks (id, url, kind, status, mime, page_url, title, size_bytes,
                   source, headers, cookies, segments, output_path, error,
                   extra, created_at, updated_at)
VALUES (:id, :url, :kind, :status, :mime, :page_url, :title, :size_bytes,
        :source, :headers, :cookies, :segments, :output_path, :error,
        :extra, :created_at, :updated_at)
"""
_UPDATE_TASK = """
UPDATE tasks SET
    url = :url, kind = :kind, status = :status, mime = :mime,
    page_url = :page_url, title = :title, size_bytes = :size_bytes,
    source = :source, headers = :headers, cookies = :cookies,
    segments = :segments, output_path = :output_path, error = :error,
    extra = :extra, updated_at = :updated_at
WHERE id = :id
"""


class _TrackedDict(dict):
    """The task's ``extra`` payload plus its load-time snapshot.

    ``MediaTask`` uses slots and cannot be weak-referenced, so the baseline for
    a three-way merge lives on the dict itself. Only dict items are serialised;
    the ``baseline`` attribute never reaches the database.
    """

    __slots__ = ("baseline",)

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        """Create a dict whose ``baseline`` starts out unset."""
        super().__init__(*args, **kwargs)
        self.baseline: dict[str, Any] | None = None


def _task_state(task: MediaTask) -> dict[str, Any]:
    """Return a detached snapshot of all persisted task columns."""
    return {
        "id": task.id,
        "url": task.url,
        "kind": task.kind.value,
        "status": task.status.value,
        "mime": task.mime,
        "page_url": task.page_url,
        "title": task.title,
        "size_bytes": task.size_bytes,
        "source": task.source,
        "headers": copy.deepcopy(dict(task.headers)),
        "cookies": copy.deepcopy(dict(task.cookies)),
        "segments": [copy.deepcopy(segment.to_dict()) for segment in task.segments],
        "output_path": task.output_path,
        "error": task.error,
        "extra": copy.deepcopy(dict(task.extra)),
        "created_at": task.created_at,
        "updated_at": task.updated_at,
    }


def _state_to_row(state: dict[str, Any]) -> dict[str, Any]:
    """Encode a task snapshot the way it is bound to SQL statements."""
    row = dict(state)
    for key in _JSON_FIELDS:
        row[key] = json.dumps(row[key], ensure_ascii=False)
    return row


def _decode_row(row: sqlite3.Row) -> dict[str, Any]:
    """Return raw task columns with their JSON fields decoded."""
    data = dict(row)
    for key in _JSON_FIELDS:
        raw = data.get(key)
        default: Any = [] if key == "segments" else {}
        try:
            data[key] = json.loads(raw) if raw else default
        except json.JSONDecodeError:
            data[key] = default
    return data


def _remember_snapshot(task: MediaTask, state: dict[str, Any] | None = None) -> MediaTask:
    """Attach the task's current (or just-persisted) snapshot to its extra dict."""
    extra = task.extra
    if not isinstance(extra, _TrackedDict):
        extra = _TrackedDict(extra or {})
        task.extra = extra
    extra.baseline = _task_state(task) if state is None else state
    return task


def _baseline_of(task: MediaTask) -> dict[str, Any] | None:
    """Return the snapshot ``task`` was loaded from, if it came from a store."""
    extra = task.extra
    return extra.baseline if isinstance(extra, _TrackedDict) else None


def _implicit_baseline(local: dict[str, Any]) -> dict[str, Any]:
    """Defaults for snapshots assembled outside the store.

    Empty/default values are then treated as "no opinion" and leave the stored
    value alone, while populated discovery fields still replace old ones.
    """
    return {
        "url": local["url"],
        "kind": local["kind"],
        "status": local["status"],
        "mime": "",
        "page_url": "",
        "title": "",
        "size_bytes": None,
        "source": "cdp",
        "headers": {},
        "cookies": {},
        "segments": [],
        "output_path": "",
        "error": "",
        "extra": {},
    }


def _merge_mapping(base: dict[str, Any], local: dict[str, Any], remote: dict[str, Any]) -> dict[str, Any]:
    """Three-way merge mappings (and nested mappings) one key at a time.

    * unchanged locally -> keep the stored value (including a remote deletion)
    * unchanged remotely -> apply the local value (including a local deletion)
    * both changed -> the local value wins, except that a local deletion never
      discards a concurrent remote change of that key.
    """
    merged: dict[str, Any] = {}
    for key in base.keys() | local.keys() | remote.keys():
        old = base.get(key, _MISSING)
        mine = local.get(key, _MISSING)
        theirs = remote.get(key, _MISSING)
        if mine == old:
            value = theirs
        elif theirs == old:
            value = mine
        elif isinstance(old, dict) and isinstance(mine, dict) and isinstance(theirs, dict):
            value = _merge_mapping(old, mine, theirs)
        elif mine is _MISSING and theirs is not _MISSING:
            value = theirs
        else:
            value = mine
        if value is not _MISSING:
            merged[key] = copy.deepcopy(value)
    return merged


def _three_way(base: Any, local: Any, remote: Any) -> Any:
    """Three-way merge a scalar or atomic value (lists, segments)."""
    if local == base:
        return remote
    if remote == base:
        return local
    return local


def _merge_common(local: dict[str, Any], base: dict[str, Any], remote: dict[str, Any]) -> dict[str, Any]:
    """Merge the columns that are shared discovery/progress information."""
    merged = dict(remote)
    merged["updated_at"] = local["updated_at"]
    for key in _SCALAR_FIELDS:
        merged[key] = _three_way(base[key], local[key], remote[key])
    for key in _MAPPING_FIELDS:
        merged[key] = _merge_mapping(base[key], local[key], remote[key])
    return merged


def _merge_for_upsert(
    local: dict[str, Any], remote: dict[str, Any], baseline: dict[str, Any] | None
) -> dict[str, Any]:
    """Merge a discovery/probe snapshot into the current row."""
    base = baseline if baseline is not None else _implicit_baseline(local)
    merged = _merge_common(local, base, remote)

    desired = local["status"]
    current = remote["status"]
    changed = baseline is None or desired != base["status"]
    if not changed or desired in _ACTIVE_STATUSES:
        # Discovery snapshots never start a download and may hold a stale
        # downloading/merging status; the lifecycle owner is the pipeline.
        merged["status"] = current
    elif desired in _DISCOVERY_STATUSES:
        # discovered <-> ready are discovery-owned, but ready is never
        # downgraded and a terminal row is never reopened by discovery.
        allowed = current in _DISCOVERY_STATUSES and not (
            current == TaskStatus.READY.value and desired == TaskStatus.DISCOVERED.value
        )
        merged["status"] = desired if allowed else current
    else:
        # Terminal states in a presented snapshot win only while the stored
        # task is still undiscovered/ready (the old CASE guard).
        merged["status"] = desired if current in _DISCOVERY_STATUSES else current

    for key in ("output_path", "error"):
        # An empty value means "I know nothing about this field", as before;
        # a changed non-empty value is a real discovery update.
        merged[key] = local[key] if local[key] and local[key] != base[key] else remote[key]
    if current == TaskStatus.COMPLETED.value:
        # A finished row's measured output belongs to the pipeline: discovery
        # may refresh title/segments/extra but must not rewrite these fields.
        merged["status"] = current
        merged["output_path"] = remote["output_path"]
        merged["error"] = remote["error"]
        merged["size_bytes"] = remote["size_bytes"]
    return merged


def _merge_for_save(
    local: dict[str, Any], remote: dict[str, Any], baseline: dict[str, Any] | None
) -> dict[str, Any]:
    """Merge a pipeline-owned snapshot, keeping concurrent additions."""
    base = baseline if baseline is not None else _implicit_baseline(local)
    merged = _merge_common(local, base, remote)
    # The pipeline owns the lifecycle: resume/force runs can leave and return
    # to the same status, and completion must win over a concurrent discovery
    # write. A stale snapshot that did not change a field still leaves it be.
    merged["status"] = local["status"]
    if local["status"] == TaskStatus.COMPLETED.value:
        # Measured from the delivered output; authoritative for this snapshot.
        merged["output_path"] = local["output_path"]
        merged["error"] = local["error"]
        merged["size_bytes"] = local["size_bytes"]
    else:
        for key in ("output_path", "error", "size_bytes"):
            merged[key] = _three_way(base[key], local[key], remote[key])
    return merged


def _write_state(conn: sqlite3.Connection, state: dict[str, Any]) -> None:
    """Update every mutable task column from a merged snapshot."""
    conn.execute(_UPDATE_TASK, _state_to_row(state))


def _from_row(row: sqlite3.Row) -> MediaTask:
    return _remember_snapshot(MediaTask.from_row(_decode_row(row)))


class Store:
    """Thin, dependency-free repository around the SQLite task database."""

    def __init__(self, path: Path | str) -> None:
        """Open the database, enable WAL and create the schema on first use."""
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            # WAL is recorded in the database file, so set it once instead of
            # on every short-lived connection.
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(_SCHEMA)

    @contextmanager
    def _connect(self, *, immediate: bool = False) -> Iterator[sqlite3.Connection]:
        """Yield a short-lived connection; ``immediate`` reserves the write lock first."""
        conn = sqlite3.connect(self.path, timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        try:
            if immediate:
                # Take SQLite's write lock before the snapshot read below, so
                # no other connection can change the row between merge and write.
                conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def upsert_task(self, task: MediaTask) -> None:
        """Insert a task or merge this snapshot's discovery changes into its row.

        Fields and JSON keys the snapshot did not change since it was loaded are
        left to the stored row, so concurrent probe/download progress survives.
        Lifecycle states owned by the pipeline (downloading, merging, terminal
        states) are never reopened by a discovery upsert.
        """
        task.touch()
        local = _task_state(task)
        baseline = _baseline_of(task)
        with self._connect(immediate=True) as conn:
            existing = conn.execute("SELECT * FROM tasks WHERE id = ?", (task.id,)).fetchone()
            if existing is None:
                conn.execute(_INSERT_TASK, _state_to_row(local))
            else:
                merged = _merge_for_upsert(local, _decode_row(existing), baseline)
                _write_state(conn, merged)
        # Remember what this object last wrote, not the merged row: keys another
        # writer owns must stay "not present in my snapshot" on the next save.
        _remember_snapshot(task, local)

    def save_task(self, task: MediaTask) -> None:
        """Merge a pipeline-owned snapshot into an existing row.

        Lifecycle fields (notably a completed status, output path, error and
        size) are authoritative, while discovery columns and JSON mappings only
        apply what this snapshot changed since it was loaded. A missing row is
        left missing, preserving the old ``UPDATE``-only behaviour.
        """
        task.touch()
        local = _task_state(task)
        baseline = _baseline_of(task)
        with self._connect(immediate=True) as conn:
            existing = conn.execute("SELECT * FROM tasks WHERE id = ?", (task.id,)).fetchone()
            if existing is not None:
                merged = _merge_for_save(local, _decode_row(existing), baseline)
                _write_state(conn, merged)
        _remember_snapshot(task, local)

    def update_status(
        self,
        task_id: str,
        status: TaskStatus,
        *,
        error: str | None = None,
        output_path: str | None = None,
    ) -> None:
        """Update status plus the optional error and output path in one statement."""
        sets = ["status = ?", "updated_at = ?"]
        params: list[Any] = [status.value, utcnow()]
        if error is not None:
            sets.append("error = ?")
            params.append(error)
        if output_path is not None:
            sets.append("output_path = ?")
            params.append(output_path)
        params.append(task_id)
        with self._connect() as conn:
            # Only fixed fragments are interpolated; every value is a bound parameter.
            conn.execute(f"UPDATE tasks SET {', '.join(sets)} WHERE id = ?", params)  # noqa: S608

    def get_task(self, task_id: str) -> MediaTask | None:
        """Return one task by exact id, or ``None`` when it does not exist."""
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        return _from_row(row) if row else None

    def find_by_prefix(self, prefix: str, limit: int = 5) -> list[MediaTask]:
        """Return tasks whose id starts with ``prefix``, newest first."""
        escaped = prefix.replace("%", r"\%").replace("_", r"\_")
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM tasks WHERE id LIKE ? ESCAPE '\\' ORDER BY created_at DESC LIMIT ?",
                (f"{escaped}%", limit),
            ).fetchall()
        return [_from_row(row) for row in rows]

    def resolve_task(self, task_id_or_prefix: str) -> MediaTask:
        """Accept a full id or an unambiguous prefix; raise on miss/ambiguity."""
        exact = self.get_task(task_id_or_prefix)
        if exact is not None:
            return exact
        matches = self.find_by_prefix(task_id_or_prefix)
        if not matches:
            raise KeyError(f"task not found: {task_id_or_prefix}")
        if len(matches) > 1:
            ids = ", ".join(t.id for t in matches)
            raise ValueError(f"ambiguous task id {task_id_or_prefix!r}, candidates: {ids}")
        return matches[0]

    def list_tasks(
        self,
        status: TaskStatus | None = None,
        kind: str | None = None,
        limit: int = 50,
    ) -> list[MediaTask]:
        """List tasks, newest first, optionally filtered by status and kind."""
        clauses: list[str] = []
        params: list[Any] = []
        if status is not None:
            clauses.append("status = ?")
            params.append(status.value)
        if kind is not None:
            clauses.append("kind = ?")
            params.append(kind)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(limit)
        with self._connect() as conn:
            rows = conn.execute(
                # Clauses are fixed strings; caller values only reach bound parameters.
                f"SELECT * FROM tasks {where} ORDER BY created_at DESC, id LIMIT ?",  # noqa: S608
                params,
            ).fetchall()
        return [_from_row(row) for row in rows]

    def tasks_for_page(self, page_url: str, limit: int = 200) -> list[MediaTask]:
        """Every task discovered on one page, oldest first (companion lookup)."""
        if not page_url:
            return []
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM tasks
                WHERE page_url = ?
                   OR EXISTS (
                       SELECT 1
                       FROM json_each(
                           CASE WHEN json_valid(extra) THEN extra ELSE '{}' END,
                           '$.page_urls'
                       )
                       WHERE json_each.type = 'text' AND json_each.value = ?
                   )
                ORDER BY created_at, id LIMIT ?
                """,
                (page_url, page_url, limit),
            ).fetchall()
        return [_from_row(row) for row in rows]

    def delete_task(self, task_id: str) -> bool:
        """Delete one task and report whether a row was removed."""
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM tasks WHERE id = ?", (task_id,))
        return cur.rowcount > 0

    def set_title(self, task_id: str, title: str) -> None:
        """Store the user-visible title of one task."""
        with self._connect() as conn:
            conn.execute(
                "UPDATE tasks SET title = ?, updated_at = ? WHERE id = ?",
                (title, utcnow(), task_id),
            )

    def counts(self) -> dict[str, int]:
        """Return the number of tasks per status."""
        with self._connect() as conn:
            rows = conn.execute("SELECT status, COUNT(*) AS n FROM tasks GROUP BY status").fetchall()
        return {row["status"]: int(row["n"]) for row in rows}

    def add_log(self, task_id: str, message: str, level: str = "INFO") -> None:
        """Append one log line for a task."""
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO task_logs (task_id, ts, level, message) VALUES (?, ?, ?, ?)",
                (task_id, utcnow(), level.upper(), message),
            )

    def logs(self, task_id: str, limit: int = 100) -> list[dict[str, str]]:
        """Newest ``limit`` log lines, returned in chronological order."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT ts, level, message FROM task_logs WHERE task_id = ? ORDER BY id DESC LIMIT ?",
                (task_id, limit),
            ).fetchall()
        return [dict(row) for row in reversed(rows)]
