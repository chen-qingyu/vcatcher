import type { MediaKind, TaskStatus } from "./types";

export const STATUS_LABELS: Record<TaskStatus, string> = {
  discovered: "已发现",
  ready: "待下载",
  downloading: "下载中",
  merging: "合并中",
  completed: "已完成",
  failed: "下载失败",
  skipped: "已跳过",
};

export const KIND_LABELS: Record<MediaKind, string> = {
  hls: "HLS",
  dash: "DASH",
  mp4: "MP4",
  webm: "WebM",
  flv: "FLV",
  ts: "TS",
  audio: "音频",
  blob: "Blob",
  other: "其他",
};

export const SOURCE_LABELS: Record<string, string> = {
  cdp: "CDP 网络监听",
  proxy: "mitmproxy 抓包",
  page: "页面探针",
  mse: "MSE 探针",
  blob: "Blob 探针",
};

export function humanSize(bytes: number | null | undefined): string {
  if (bytes === null || bytes === undefined || Number.isNaN(bytes)) return "—";
  const units = ["B", "KiB", "MiB", "GiB", "TiB"];
  let value = Math.max(0, bytes);
  let index = 0;
  while (value >= 1024 && index < units.length - 1) {
    value /= 1024;
    index += 1;
  }
  if (index === 0) return `${Math.round(value)} B`;
  return `${value.toFixed(value >= 100 ? 0 : 1)} ${units[index]}`;
}

export function humanDuration(seconds: number | null | undefined): string {
  if (!seconds || seconds <= 0) return "—";
  const total = Math.round(seconds);
  const hours = Math.floor(total / 3600);
  const minutes = Math.floor((total % 3600) / 60);
  const secs = total % 60;
  if (hours > 0) {
    return `${hours}:${String(minutes).padStart(2, "0")}:${String(secs).padStart(2, "0")}`;
  }
  return `${minutes}:${String(secs).padStart(2, "0")}`;
}

export function humanElapsed(seconds: number | null | undefined): string {
  const total = Math.max(0, Math.round(seconds ?? 0));
  const hours = Math.floor(total / 3600);
  const minutes = Math.floor((total % 3600) / 60);
  const secs = total % 60;
  if (hours > 0) return `${hours} 小时 ${minutes} 分`;
  if (minutes > 0) return `${minutes} 分 ${secs} 秒`;
  return `${secs} 秒`;
}

export function formatClock(epochSeconds: number): string {
  const date = new Date(epochSeconds * 1000);
  if (Number.isNaN(date.getTime())) return "";
  return [date.getHours(), date.getMinutes(), date.getSeconds()]
    .map((part) => String(part).padStart(2, "0"))
    .join(":");
}

function validDate(value: string): Date | null {
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? null : date;
}

export function formatDateTime(value: string | null | undefined): string {
  if (!value) return "—";
  const date = validDate(value);
  if (!date) return value;
  const day = [date.getFullYear(), date.getMonth() + 1, date.getDate()]
    .map((part, index) => String(part).padStart(index === 0 ? 4 : 2, "0"))
    .join("-");
  const time = [date.getHours(), date.getMinutes()].map((part) => String(part).padStart(2, "0")).join(":");
  return `${day} ${time}`;
}

export function formatLogTime(value: string): string {
  const date = validDate(value);
  if (!date) return value;
  const day = [date.getFullYear(), date.getMonth() + 1, date.getDate()]
    .map((part, index) => String(part).padStart(index === 0 ? 4 : 2, "0"))
    .join("-");
  const time = [date.getHours(), date.getMinutes(), date.getSeconds()]
    .map((part) => String(part).padStart(2, "0"))
    .join(":");
  return `${day} ${time}`;
}

export function formatDomain(url: string): string {
  if (!url) return "";
  try {
    const parsed = new URL(url.startsWith("blob:") ? url.slice(5) : url);
    return parsed.hostname.replace(/^www\./, "") || parsed.protocol.replace(":", "");
  } catch {
    if (url.startsWith("blob:")) return "blob URL";
    return url;
  }
}

export function formatNumber(value: number): string {
  return new Intl.NumberFormat("zh-CN").format(value);
}
