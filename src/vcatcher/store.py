"""SQLite persistence for media tasks and per-task log lines.

The schema is created on first use; there is no upgrade path, so a schema
change means deleting ``tasks.db`` and starting over.
"""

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


def _to_row(task: MediaTask) -> dict[str, Any]:
    row = task.to_row()
    for key in _JSON_FIELDS:
        row[key] = json.dumps(row[key], ensure_ascii=False)
    return row


def _from_row(row: sqlite3.Row) -> MediaTask:
    data = dict(row)
    for key in _JSON_FIELDS:
        raw = data.get(key)
        try:
            data[key] = json.loads(raw) if raw else ({} if key != "segments" else [])
        except json.JSONDecodeError:
            data[key] = {} if key != "segments" else []
    return MediaTask.from_row(data)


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
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.path, timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def upsert_task(self, task: MediaTask) -> None:
        """Insert or refresh discovery metadata without losing download progress."""
        task.touch()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO tasks (id, url, kind, status, mime, page_url, title, size_bytes,
                                   source, headers, cookies, segments, output_path, error,
                                   extra, created_at, updated_at)
                VALUES (:id, :url, :kind, :status, :mime, :page_url, :title, :size_bytes,
                        :source, :headers, :cookies, :segments, :output_path, :error,
                        :extra, :created_at, :updated_at)
                ON CONFLICT(id) DO UPDATE SET
                    url         = excluded.url,
                    kind        = excluded.kind,
                    mime        = excluded.mime,
                    page_url    = excluded.page_url,
                    title       = excluded.title,
                    size_bytes  = excluded.size_bytes,
                    source      = excluded.source,
                    headers     = excluded.headers,
                    cookies     = excluded.cookies,
                    segments    = excluded.segments,
                    extra       = excluded.extra,
                    updated_at  = excluded.updated_at,
                    status      = CASE
                                    WHEN tasks.status IN ('discovered', 'ready')
                                    THEN excluded.status ELSE tasks.status
                                  END,
                    output_path = CASE WHEN excluded.output_path != ''
                                       THEN excluded.output_path ELSE tasks.output_path END,
                    error       = CASE WHEN excluded.error != ''
                                       THEN excluded.error ELSE tasks.error END
                """,
                _to_row(task),
            )

    def save_task(self, task: MediaTask) -> None:
        """Persist the full task state (used by the download pipeline)."""
        task.touch()
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE tasks SET
                    url = :url, kind = :kind, status = :status, mime = :mime,
                    page_url = :page_url, title = :title, size_bytes = :size_bytes,
                    source = :source, headers = :headers, cookies = :cookies,
                    segments = :segments, output_path = :output_path, error = :error,
                    extra = :extra, updated_at = :updated_at
                WHERE id = :id
                """,
                _to_row(task),
            )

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
                "SELECT * FROM tasks WHERE page_url = ? ORDER BY created_at, id LIMIT ?",
                (page_url, limit),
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
