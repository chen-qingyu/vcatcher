"""Reclaim disk space from work directories nothing can resume from.

Segments live in ``<home>/work/<task-id>/``. Two kinds of leftovers accumulate:

* tasks that are no longer in the database (a re-capture creates a new task id
  because signed URLs change), and
* tasks the user gave up on (failed / skipped), whose segments are only worth
  keeping while the URLs are still valid.

Completed tasks keep their segments on purpose (``general.keep_segments``), so
they are only cleaned when asked for explicitly.
"""

import logging
import shutil
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from ..models import ACTIVE_STATUSES, TaskStatus

if TYPE_CHECKING:
    from pathlib import Path

    from ..config import Settings
    from ..store import Store

logger = logging.getLogger("vcatcher.cleanup")


@dataclass(slots=True)
class CleanupEntry:
    """One work directory considered for cleanup."""

    path: Path
    size: int
    reason: str


@dataclass(slots=True)
class CleanupPlan:
    """Work directories to remove and to keep, with the reason for each."""

    remove: list[CleanupEntry] = field(default_factory=list)
    keep: list[CleanupEntry] = field(default_factory=list)

    @property
    def total_bytes(self) -> int:
        """Return the total size of everything that will be removed."""
        return sum(entry.size for entry in self.remove)

    @property
    def empty(self) -> bool:
        """Return whether the plan has nothing to remove."""
        return not self.remove


def work_root(settings: Settings) -> Path:
    """Return the directory that holds one work directory per task."""
    return settings.work_dir


def build_plan(
    settings: Settings,
    store: Store,
    *,
    failed: bool = False,
    completed: bool = False,
    everything: bool = False,
) -> CleanupPlan:
    """Decide which work directories can go, without touching the disk."""
    plan = CleanupPlan()
    root = work_root(settings)
    if not root.is_dir():
        return plan

    for entry in sorted(root.iterdir()):
        if not entry.is_dir():
            continue
        size = _dir_size(entry)
        task = store.get_task(entry.name)
        if task is None:
            plan.remove.append(CleanupEntry(entry, size, "任务已不在数据库（旧任务）"))
            continue
        if task.status in ACTIVE_STATUSES:
            plan.keep.append(CleanupEntry(entry, size, "正在下载"))
            continue
        if everything:
            plan.remove.append(CleanupEntry(entry, size, f"状态 {task.status.value}"))
        elif task.status is TaskStatus.FAILED:
            _decide(plan, entry, size, failed, "失败，可重试续传")
        elif task.status is TaskStatus.SKIPPED:
            _decide(plan, entry, size, failed, "已跳过")
        elif task.status is TaskStatus.COMPLETED:
            _decide(plan, entry, size, completed, "已完成（保留分片）")
        else:
            plan.keep.append(CleanupEntry(entry, size, "尚未下载"))
    return plan


def apply_plan(plan: CleanupPlan) -> CleanupPlan:
    """Delete everything in ``plan.remove``; returns what actually went away."""
    done = CleanupPlan(keep=list(plan.keep))
    for entry in plan.remove:
        try:
            shutil.rmtree(entry.path)
        except OSError as exc:
            logger.warning("failed to remove %s: %s", entry.path, exc)
            done.keep.append(CleanupEntry(entry.path, entry.size, f"删除失败：{exc}"))
        else:
            done.remove.append(entry)
    return done


def _decide(plan: CleanupPlan, entry: Path, size: int, remove: bool, reason: str) -> None:
    target = plan.remove if remove else plan.keep
    target.append(CleanupEntry(entry, size, reason))


def _dir_size(root: Path) -> int:
    total = 0
    for path in root.rglob("*"):
        try:
            if path.is_file():
                total += path.stat().st_size
        except OSError:
            continue
    return total
