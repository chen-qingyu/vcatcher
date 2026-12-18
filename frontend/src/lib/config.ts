import type { ConfigValue } from "./types";

export interface SettingMeta {
  label: string;
  unit?: string;
  placeholder?: string;
  min?: number;
  max?: number;
  step?: number;
  wide?: boolean;
  options?: { value: string; label: string }[];
}

export interface ConfigSectionMeta {
  id: string;
  title: string;
  description: string;
  icon: "folder" | "radar" | "network" | "download" | "waveform" | "panel";
}

export const CONFIG_SECTIONS: ConfigSectionMeta[] = [
  {
    id: "general",
    title: "通用与存储",
    description: "配置成品与工作目录，以及合并后的分片保留策略。",
    icon: "folder",
  },
  {
    id: "capture",
    title: "捕获",
    description: "控制受控浏览器、监听时长与自动下载阈值。",
    icon: "radar",
  },
  {
    id: "capture.proxy",
    title: "代理抓包",
    description: "mitmproxy 兜底抓包与上游代理链路，用于发现 CDP 看不到的媒体请求。",
    icon: "network",
  },
  {
    id: "download",
    title: "下载",
    description: "调节并行下载、分片并发、重试次数与限速。",
    icon: "download",
  },
  {
    id: "ffmpeg",
    title: "合并",
    description: "指定用于封装和校验媒体文件的 ffmpeg。",
    icon: "waveform",
  },
  {
    id: "panel",
    title: "面板",
    description: "本地面板的端口以及启动时是否自动打开浏览器。",
    icon: "panel",
  },
];

const BROWSER_OPTIONS = [
  { value: "msedge", label: "Microsoft Edge（系统）" },
  { value: "chrome", label: "Google Chrome（系统）" },
  { value: "chromium", label: "Playwright Chromium（自带）" },
];

export const SETTING_META: Record<string, SettingMeta> = {
  "general.output_dir": { label: "成品保存目录", placeholder: "留空使用默认 downloads", wide: true },
  "general.work_dir": { label: "分片工作目录", placeholder: "留空使用数据目录下的 work", wide: true },
  "general.keep_segments": { label: "合并后保留分片" },
  "capture.headless": { label: "无头模式" },
  "capture.channel": { label: "浏览器通道", options: BROWSER_OPTIONS },
  "capture.listen_seconds": { label: "监听时长上限", unit: "秒", min: 1, step: 1 },
  "capture.auto_download": { label: "识别后自动下载" },
  "capture.auto_download_min_seconds": { label: "自动下载最短时长", unit: "秒", min: 0, step: 1 },
  "capture.auto_download_min_size_mb": { label: "自动下载最小大小", unit: "MiB", min: 0, step: 0.1 },
  "capture.proxy.enabled": { label: "启用 mitmproxy 抓包" },
  "capture.proxy.upstream": {
    label: "上游代理地址",
    placeholder: "http://127.0.0.1:7897",
    wide: true,
  },
  "download.concurrency": { label: "并发下载任务数", unit: "个", min: 1, step: 1 },
  "download.segment_workers": { label: "单任务分片并发", unit: "个", min: 1, step: 1 },
  "download.retries": { label: "请求失败重试次数", unit: "次", min: 0, step: 1 },
  "download.rate_limit_kbps": { label: "单任务下载限速", unit: "KiB/s", min: 0, step: 1 },
  "download.proxy": { label: "下载代理", placeholder: "留空直连或复用捕获上游代理", wide: true },
  "ffmpeg.path": { label: "ffmpeg 可执行文件", placeholder: "留空从 PATH 查找", wide: true },
  "panel.port": { label: "面板端口", min: 1, max: 65535, step: 1 },
  "panel.auto_open": { label: "启动时自动打开浏览器" },
};

export function configSectionForPath(path: string): string {
  if (path.startsWith("capture.proxy.")) return "capture.proxy";
  return path.split(".")[0] ?? "general";
}

export function settingLabel(path: string): string {
  return SETTING_META[path]?.label ?? path.split(".").slice(1).join(".");
}

export type DraftValue = string | boolean;
export type ConfigDraft = Record<string, DraftValue>;

export function buildDraft(values: Record<string, ConfigValue>): ConfigDraft {
  const draft: ConfigDraft = {};
  for (const [path, meta] of Object.entries(values)) {
    if (meta.type === "bool") {
      draft[path] = Boolean(meta.value);
    } else if (meta.type === "list") {
      draft[path] = Array.isArray(meta.value) ? meta.value.join(", ") : "";
    } else {
      draft[path] = meta.value === null || meta.value === undefined ? "" : String(meta.value);
    }
  }
  return draft;
}

export function normalizeDraft(value: DraftValue, type: ConfigValue["type"]): string {
  if (type === "bool") return String(Boolean(value));
  if (type === "list") {
    return String(value)
      .split(",")
      .map((item) => item.trim())
      .filter(Boolean)
      .join(", ");
  }
  return String(value);
}

export function normalizeOriginal(meta: ConfigValue): string {
  if (meta.type === "bool") return String(Boolean(meta.value));
  if (meta.type === "list") {
    return Array.isArray(meta.value) ? meta.value.join(", ") : "";
  }
  return meta.value === null || meta.value === undefined ? "" : String(meta.value);
}

export function serializeDraft(value: DraftValue, type: ConfigValue["type"]): string {
  return normalizeDraft(value, type);
}

export function dirtySettingPaths(
  values: Record<string, ConfigValue>,
  draft: ConfigDraft,
): string[] {
  return Object.keys(values).filter((path) => {
    const meta = values[path];
    if (!meta || !(path in draft)) return false;
    return normalizeDraft(draft[path], meta.type) !== normalizeOriginal(meta);
  });
}
