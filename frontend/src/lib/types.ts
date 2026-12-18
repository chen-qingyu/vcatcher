export type ViewId = "workbench" | "tasks" | "config" | "maintenance";

export type TaskStatus =
  | "discovered"
  | "ready"
  | "downloading"
  | "merging"
  | "completed"
  | "failed"
  | "skipped";

export type MediaKind =
  | "hls"
  | "dash"
  | "mp4"
  | "webm"
  | "flv"
  | "ts"
  | "audio"
  | "blob"
  | "other";

export interface JobState {
  task_id: string;
  status: "queued" | "running" | "completed" | "failed";
  message: string;
  bytes_done: number;
  bytes_total: number | null;
  completed: number;
  total: number;
  started_at: number;
  finished_at: number | null;
}

export interface Task {
  id: string;
  kind: MediaKind;
  status: TaskStatus;
  title: string;
  url: string;
  page_url: string;
  mime: string;
  source: string;
  size_bytes: number | null;
  segments: number;
  duration: number | null;
  output_path: string;
  error: string;
  created_at: string;
  updated_at: string;
  drm: boolean;
  mse: boolean;
  downloadable: boolean;
  job: JobState | null;
}

export interface TaskDetail extends Task {
  extra: Record<string, unknown>;
  headers: string[];
}

export interface TaskThresholds {
  min_seconds: number;
  min_size_mb: number;
}

export interface TasksPayload {
  tasks: Task[];
  counts: Record<string, number>;
  output_dir: string;
  filter: TaskThresholds;
}

export interface TaskDetailPayload {
  task: TaskDetail;
  logs: LogEntry[];
  job: JobState | null;
}

export interface LogEntry {
  ts: string;
  level: string;
  message: string;
}

export interface CaptureEvent {
  kind: string;
  message: string;
  task_id: string;
  at: number;
  data: Record<string, unknown>;
}

export interface CaptureSnapshot {
  state: "idle" | "running" | "finished" | "failed" | string;
  url: string;
  error: string;
  started_at: number;
  finished_at: number | null;
  elapsed: number;
  auto_download: boolean;
  armed: boolean;
  task_ids: string[];
  auto_progress: Record<string, Record<string, unknown>>;
  events: CaptureEvent[];
}

export interface CapturePayload {
  capture: CaptureSnapshot | null;
}

export interface CaptureRequest {
  url: string;
  headless: boolean;
  use_proxy: boolean;
  auto_download: boolean;
  open_only: boolean;
  channel?: string;
  seconds?: number;
}

export interface HealthPayload {
  ok: boolean;
  version: string;
  running: string[];
  capturing: boolean;
  home: string;
}

export interface ConfigValue {
  value: unknown;
  type: "bool" | "int" | "float" | "list" | "str" | "path" | "other";
  help: string;
  has_credentials?: boolean;
}

export interface ConfigPayload {
  config_path: string;
  values: Record<string, ConfigValue>;
  paths: Record<string, string>;
}

export interface CleanEntry {
  id: string;
  size: number;
  reason: string;
  path: string;
}

export interface CleanPlan {
  remove: CleanEntry[];
  keep: CleanEntry[];
  total_bytes: number;
  work_root: string;
}

export interface CleanResult {
  removed: CleanEntry[];
  bytes: number;
  errors: CleanEntry[];
}

export interface DoctorCheck {
  name: string;
  status: "ok" | "warn" | "fail" | string;
  detail: string;
}

export interface DoctorPayload {
  checks: DoctorCheck[];
  ok: boolean;
}

export interface DeleteTasksResult {
  deleted: string[];
  skipped: { id: string; reason: string }[];
}

export interface PendingDownloadResult {
  started: string[];
  queued: string[];
  failed: { id: string; error: string }[];
}

export type ToastTone = "success" | "error" | "info";

export interface ToastItem {
  id: number;
  message: string;
  tone: ToastTone;
}
