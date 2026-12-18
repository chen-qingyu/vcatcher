import type { JobState, Task, TaskThresholds } from "./types";

export type StatusGroup = "all" | "pending" | "active" | "completed" | "failed" | "skipped";
export type SortKey =
  | "created"
  | "updated"
  | "title"
  | "kind"
  | "status"
  | "size"
  | "segments"
  | "duration"
  | "id";
export type SortDirection = 1 | -1;

export interface TaskFilters {
  query: string;
  group: StatusGroup;
  kind: string;
}

export interface TaskSummary {
  all: number;
  pending: number;
  active: number;
  completed: number;
  failed: number;
  skipped: number;
}

export const DEFAULT_THRESHOLDS: TaskThresholds = { min_seconds: 60, min_size_mb: 3 };

export const STATUS_GROUP_LABELS: Record<StatusGroup, string> = {
  all: "全部状态",
  pending: "待下载",
  active: "下载中",
  completed: "已完成",
  failed: "失败",
  skipped: "已跳过",
};

export const SORT_LABELS: Record<SortKey, string> = {
  created: "最新入库",
  updated: "最近更新",
  title: "标题",
  kind: "媒体类型",
  status: "状态",
  size: "文件大小",
  segments: "分片数量",
  duration: "时长",
  id: "任务 ID",
};

export function isBusy(task: Task): boolean {
  const jobActive = task.job?.status === "running" || task.job?.status === "queued";
  return jobActive || task.status === "downloading" || task.status === "merging";
}

export function statusGroup(task: Task): Exclude<StatusGroup, "all"> {
  if (isBusy(task)) return "active";
  if (task.status === "completed") return "completed";
  if (task.status === "failed") return "failed";
  if (task.status === "skipped") return "skipped";
  return "pending";
}

export function summarizeCounts(counts: Record<string, number>): TaskSummary {
  const value = (key: string) => Math.max(0, counts[key] ?? 0);
  const pending = value("discovered") + value("ready");
  const active = value("downloading") + value("merging");
  return {
    all: Object.values(counts).reduce((sum, count) => sum + Math.max(0, count), 0),
    pending,
    active,
    completed: value("completed"),
    failed: value("failed"),
    skipped: value("skipped"),
  };
}

export function groupCounts(tasks: Task[]): Record<StatusGroup, number> {
  const result: Record<StatusGroup, number> = {
    all: tasks.length,
    pending: 0,
    active: 0,
    completed: 0,
    failed: 0,
    skipped: 0,
  };
  for (const task of tasks) result[statusGroup(task)] += 1;
  return result;
}

export function qualifies(task: Task, thresholds: TaskThresholds = DEFAULT_THRESHOLDS): boolean {
  const duration = task.duration ?? 0;
  const size = task.size_bytes ?? 0;
  return duration >= thresholds.min_seconds || size >= thresholds.min_size_mb * 1024 * 1024;
}

export function filterTasks(tasks: Task[], filters: TaskFilters): Task[] {
  const query = filters.query.trim().toLowerCase();
  return tasks.filter((task) => {
    if (filters.group !== "all" && statusGroup(task) !== filters.group) return false;
    if (filters.kind && task.kind !== filters.kind) return false;
    if (!query) return true;
    return `${task.id} ${task.title} ${task.url} ${task.page_url}`.toLowerCase().includes(query);
  });
}

function sortValue(task: Task, key: SortKey): string | number | null {
  switch (key) {
    case "created":
      return task.created_at;
    case "updated":
      return task.updated_at;
    case "title":
      return task.title || task.url;
    case "kind":
      return task.kind;
    case "status":
      return task.status;
    case "size":
      return task.size_bytes;
    case "segments":
      return task.kind === "hls" || task.kind === "dash" ? task.segments : null;
    case "duration":
      return task.duration;
    case "id":
      return task.id;
  }
}

export function defaultDirection(key: SortKey): SortDirection {
  if (key === "size" || key === "segments" || key === "duration" || key === "created" || key === "updated") {
    return -1;
  }
  return 1;
}

export function sortTasks(tasks: Task[], key: SortKey, direction: SortDirection): Task[] {
  return tasks.slice().sort((left, right) => {
    const a = sortValue(left, key);
    const b = sortValue(right, key);
    const aMissing = a === null || a === undefined || a === "";
    const bMissing = b === null || b === undefined || b === "";
    if (aMissing && bMissing) return left.id.localeCompare(right.id);
    if (aMissing) return 1;
    if (bMissing) return -1;
    let compared: number;
    if (typeof a === "number" && typeof b === "number") compared = a - b;
    else compared = String(a).localeCompare(String(b), "zh-CN", { numeric: true });
    if (compared === 0) compared = left.id.localeCompare(right.id);
    return compared * direction;
  });
}

export interface JobProgress {
  percent: number | null;
  label: string;
  failed?: boolean;
}

export function jobProgress(task: Task): JobProgress | null {
  const job: JobState | null = task.job;
  if (!job) {
    if (task.status === "downloading") return { percent: null, label: "正在下载" };
    if (task.status === "merging") return { percent: null, label: "正在合并音视频" };
    return null;
  }
  if (job.status === "queued") return { percent: null, label: job.message || "排队中" };
  if (job.status === "failed") return { percent: null, label: "下载失败", failed: true };
  if (job.status !== "running") return null;

  const totalSegments = job.total || 0;
  const done = job.completed || 0;
  const totalBytes = job.bytes_total || task.size_bytes || 0;
  let percent = 0;
  if (totalSegments > 0) percent = Math.min(100, (done / totalSegments) * 100);
  else if (totalBytes > 0) percent = Math.min(100, ((job.bytes_done || 0) / totalBytes) * 100);

  let label: string;
  if (totalSegments > 0) label = `${done}/${totalSegments} · ${percent.toFixed(0)}%`;
  else if (totalBytes > 0) label = `${percent.toFixed(0)}% · ${(job.bytes_done / 1024 / 1024).toFixed(1)} MiB`;
  else label = job.message || "下载中";
  return { percent, label };
}

export function sortRecent(tasks: Task[], limit = 5): Task[] {
  const priority = (task: Task) => (statusGroup(task) === "active" ? 0 : 1);
  return tasks
    .slice()
    .sort((a, b) => {
      const p = priority(a) - priority(b);
      if (p !== 0) return p;
      return b.created_at.localeCompare(a.created_at) || b.id.localeCompare(a.id);
    })
    .slice(0, limit);
}
