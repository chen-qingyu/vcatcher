import type {
  CaptureSnapshot,
  CleanPlan,
  ConfigPayload,
  DoctorPayload,
  Task,
  TaskDetail,
  TasksPayload,
} from "../lib/types";

export function makeTask(overrides: Partial<Task> = {}): Task {
  return {
    id: "a1b2c3d4e5",
    kind: "mp4",
    status: "ready",
    title: "示例视频",
    url: "https://cdn.example.com/video.mp4",
    page_url: "https://www.example.com/watch",
    mime: "video/mp4",
    source: "cdp",
    size_bytes: 120 * 1024 * 1024,
    segments: 0,
    duration: 420,
    output_path: "",
    error: "",
    created_at: "2026-12-18T02:00:00+00:00",
    updated_at: "2026-12-18T02:00:00+00:00",
    drm: false,
    mse: false,
    downloadable: true,
    job: null,
    ...overrides,
  };
}

export function makeTasksPayload(tasks: Task[]): TasksPayload {
  const counts: Record<string, number> = {};
  for (const task of tasks) counts[task.status] = (counts[task.status] ?? 0) + 1;
  return {
    tasks,
    counts,
    output_dir: "C:\\Media\\downloads",
    filter: { min_seconds: 60, min_size_mb: 3 },
  };
}

export const sampleConfig: ConfigPayload = {
  config_path: "C:\\Media\\config.toml",
  values: {
    "general.output_dir": { value: "C:\\Media\\downloads", type: "str", help: "成品保存目录。" },
    "general.work_dir": { value: "", type: "str", help: "分片工作目录。" },
    "general.keep_segments": { value: false, type: "bool", help: "是否保留分片。" },
    "capture.headless": { value: false, type: "bool", help: "是否无头运行。" },
    "capture.channel": { value: "msedge", type: "str", help: "浏览器通道。" },
    "capture.listen_seconds": { value: 3600, type: "float", help: "监听时长上限。" },
    "capture.auto_download": { value: true, type: "bool", help: "识别到媒体就自动下载。" },
    "capture.auto_download_min_seconds": { value: 60, type: "float", help: "最短时长。" },
    "capture.auto_download_min_size_mb": { value: 3, type: "float", help: "最小大小。" },
    "capture.proxy.enabled": { value: true, type: "bool", help: "启用代理抓包。" },
    "capture.proxy.upstream": {
      value: "http://***@127.0.0.1:7897",
      type: "str",
      help: "上游代理地址。",
      has_credentials: true,
    },
    "download.concurrency": { value: 4, type: "int", help: "并发任务数。" },
    "download.segment_workers": { value: 4, type: "int", help: "分片并发。" },
    "download.retries": { value: 3, type: "int", help: "重试次数。" },
    "download.rate_limit_kbps": { value: 0, type: "int", help: "限速。" },
    "download.proxy": { value: "", type: "str", help: "下载代理。" },
    "ffmpeg.path": { value: "", type: "str", help: "ffmpeg 路径。" },
    "panel.port": { value: 8765, type: "int", help: "面板端口。" },
    "panel.auto_open": { value: true, type: "bool", help: "启动时打开浏览器。" },
  },
  paths: {
    home: "C:\\Media\\home",
    output: "C:\\Media\\downloads",
    work: "C:\\Media\\work",
    db: "C:\\Media\\home\\tasks.db",
    logs: "C:\\Media\\logs",
    profile: "C:\\Media\\profile",
    proxy: "C:\\Media\\proxy",
  },
};

export const idleCapture: CaptureSnapshot = {
  state: "finished",
  url: "https://example.com/watch",
  error: "",
  started_at: 1_700_000_000,
  finished_at: 1_700_000_020,
  elapsed: 20,
  auto_download: true,
  armed: true,
  task_ids: ["a1b2c3d4e5"],
  auto_progress: {},
  events: [],
};

export function makeDetail(overrides: Partial<TaskDetail> = {}): TaskDetail {
  return {
    ...makeTask(),
    extra: { codecs: "avc1.640028,mp4a.40.2" },
    headers: ["Referer", "User-Agent"],
    ...overrides,
  };
}

export const emptyCleanPlan: CleanPlan = {
  remove: [],
  keep: [],
  total_bytes: 0,
  work_root: "C:\\Media\\work",
};

export const okDoctor: DoctorPayload = {
  ok: true,
  checks: [{ name: "Python", status: "ok", detail: "3.14.5" }],
};
