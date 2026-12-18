import type {
  CapturePayload,
  CaptureRequest,
  CleanPlan,
  CleanResult,
  ConfigPayload,
  DeleteTasksResult,
  DoctorPayload,
  PendingDownloadResult,
  TaskDetailPayload,
  TasksPayload,
} from "./types";

type QueryValue = string | number | boolean | null | undefined;

interface RequestOptions {
  method?: "GET" | "POST" | "DELETE";
  body?: unknown;
  params?: Record<string, QueryValue>;
}

export class ApiError extends Error {
  status: number;

  constructor(message: string, status: number) {
    super(message);
    this.name = "ApiError";
    this.status = status;
  }
}

export function errorMessage(error: unknown): string {
  if (error instanceof Error) return error.message;
  return String(error);
}

function panelToken(): string {
  return document.querySelector<HTMLMetaElement>('meta[name="vcatcher-token"]')?.content?.trim() ?? "";
}

function buildUrl(path: string, params?: Record<string, QueryValue>): string {
  if (!params) return path;
  const search = new URLSearchParams();
  for (const [key, value] of Object.entries(params)) {
    if (value === undefined || value === null) continue;
    search.set(key, String(value));
  }
  const query = search.toString();
  return query ? `${path}?${query}` : path;
}

export async function request<T>(path: string, options: RequestOptions = {}): Promise<T> {
  const method = options.method ?? "GET";
  const headers: Record<string, string> = { Accept: "application/json" };
  if (method !== "GET") headers["X-Vcatcher-Token"] = panelToken();
  if (options.body !== undefined) headers["Content-Type"] = "application/json";

  let response: Response;
  try {
    response = await fetch(buildUrl(path, options.params), {
      method,
      headers,
      body: options.body === undefined ? undefined : JSON.stringify(options.body),
    });
  } catch {
    throw new ApiError("无法连接到本地面板，请确认 vcatcher 仍在运行。", 0);
  }

  let data: unknown = null;
  const contentType = response.headers.get("content-type") ?? "";
  if (contentType.includes("json")) {
    try {
      data = await response.json();
    } catch {
      data = null;
    }
  }

  if (!response.ok) {
    const detail =
      data && typeof data === "object" && "detail" in data && typeof data.detail === "string"
        ? data.detail
        : `请求失败（${response.status} ${response.statusText}）`;
    throw new ApiError(detail, response.status);
  }
  return data as T;
}

export const api = {
  tasks: () => request<TasksPayload>("/api/tasks", { params: { limit: 500 } }),
  taskDetail: (taskId: string) =>
    request<TaskDetailPayload>(`/api/tasks/${encodeURIComponent(taskId)}`),
  health: () => request<import("./types").HealthPayload>("/api/health"),
  capture: () => request<import("./types").CapturePayload>("/api/capture", { params: { events: 200 } }),
  startCapture: (payload: CaptureRequest) =>
    request<CapturePayload>("/api/capture", { method: "POST", body: payload }),
  armCapture: () => request<CapturePayload>("/api/capture/arm", { method: "POST" }),
  stopCapture: () => request<{ stopped: boolean }>("/api/capture/stop", { method: "POST" }),
  config: () => request<ConfigPayload>("/api/config"),
  reloadConfig: () => request<ConfigPayload>("/api/config/reload", { method: "POST" }),
  saveConfig: (path: string, value: string) =>
    request<{ path: string; value: unknown; saved: string }>("/api/config", {
      method: "POST",
      body: { path, value },
    }),
  doctor: () => request<DoctorPayload>("/api/doctor"),
  cleanPreview: (flags: { failed: boolean; completed: boolean; everything: boolean }) =>
    request<CleanPlan>("/api/clean", {
      params: {
        failed: flags.failed || undefined,
        completed: flags.completed || undefined,
        everything: flags.everything || undefined,
      },
    }),
  cleanApply: (flags: { failed: boolean; completed: boolean; everything: boolean }) =>
    request<CleanResult>("/api/clean", { method: "POST", body: flags }),
  deleteTask: (taskId: string) =>
    request<{ deleted: boolean }>(`/api/tasks/${encodeURIComponent(taskId)}`, { method: "DELETE" }),
  deleteTasks: (ids: string[]) =>
    request<DeleteTasksResult>("/api/tasks/delete", { method: "POST", body: { ids } }),
  download: (
    taskId: string,
    options: { force?: boolean; keepSegments?: boolean; outputDir?: string },
  ) =>
    request<{ job: unknown }>(`/api/tasks/${encodeURIComponent(taskId)}/download`, {
      method: "POST",
      params: {
        force: options.force ? true : undefined,
        keep_segments: options.keepSegments === undefined ? undefined : options.keepSegments,
        output_dir: options.outputDir || undefined,
      },
    }),
  downloadPending: () =>
    request<PendingDownloadResult>("/api/download/pending", { method: "POST" }),
  openOutputDir: () => request<{ revealed: string }>("/api/open/output-dir", { method: "POST" }),
  openTask: (taskId: string) =>
    request<{ opened: string }>(`/api/tasks/${encodeURIComponent(taskId)}/open`, { method: "POST" }),
  revealTask: (taskId: string) =>
    request<{ revealed: string; folder: string }>(
      `/api/tasks/${encodeURIComponent(taskId)}/reveal`,
      { method: "POST" },
    ),
};
