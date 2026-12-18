import {
  Download,
  ExternalLink,
  FolderOpen,
  Globe,
  Info,
  ShieldAlert,
  Trash2,
} from "lucide-react";
import {
  STATUS_LABELS,
  formatDateTime,
  formatDomain,
  formatNumber,
  humanDuration,
  humanSize,
} from "../lib/format";
import { isBusy, jobProgress, statusGroup } from "../lib/tasks";
import type { Task } from "../lib/types";
import { KindTile } from "./KindTile";

export interface TaskActionHandlers {
  onOpenDetail: (task: Task) => void;
  onDownload: (task: Task) => void;
  onOpenFile: (task: Task) => void;
  onReveal: (task: Task) => void;
  onDelete: (task: Task) => void;
}

interface TaskRowProps extends TaskActionHandlers {
  task: Task;
  selectable?: boolean;
  selected?: boolean;
  onToggleSelect?: (taskId: string) => void;
}

export function TaskRow({
  task,
  selectable = false,
  selected = false,
  onToggleSelect,
  onOpenDetail,
  onDownload,
  onOpenFile,
  onReveal,
  onDelete,
}: TaskRowProps) {
  const busy = isBusy(task);
  const group = statusGroup(task);
  const progress = jobProgress(task);
  const jobQueued = task.job?.status === "queued";
  const statusLabel = jobQueued ? "排队中" : (STATUS_LABELS[task.status] ?? task.status);
  const errorText = task.error || (task.job?.status === "failed" ? task.job.message : "");
  const showError = Boolean(errorText) && (task.status === "failed" || task.status === "skipped" || task.job?.status === "failed");
  const isPlaylist = task.kind === "hls" || task.kind === "dash";
  const title = task.title || task.url;
  const sourceUrl = task.page_url || task.url;
  const canOpenFile = task.status === "completed" && Boolean(task.output_path);
  const canReveal = Boolean(task.output_path) || task.status === "completed";
  const downloadTitle = !task.downloadable
    ? "该媒体没有可直接下载的地址"
    : busy
      ? "任务正在处理中"
      : "选择输出目录和下载选项";
  const downloadDisabled = !task.downloadable || busy;

  return (
    <article className={`task-row${selected ? " is-selected" : ""}`} data-status={group} data-kind={task.kind}>
      {selectable ? (
        <label className="task-check">
          <input
            type="checkbox"
            checked={selected}
            aria-label={`选择任务 ${title}`}
            onChange={() => onToggleSelect?.(task.id)}
          />
          <span className="custom-checkbox" aria-hidden="true" />
        </label>
      ) : (
        <span className="task-select-spacer" aria-hidden="true" />
      )}

      <KindTile kind={task.kind} />

      <div className="task-main">
        <div className="task-title-line">
          <button type="button" className="task-title" title={title} onClick={() => onOpenDetail(task)}>
            {title}
          </button>
          {task.drm ? (
            <span className="mini-badge mini-badge-warn" title="检测到 DRM 保护">
              <ShieldAlert size={11} aria-hidden="true" />
              DRM
            </span>
          ) : null}
          {task.mse ? (
            <span className="mini-badge" title="由页面 MSE 探针识别">
              MSE
            </span>
          ) : null}
        </div>
        <div className="task-subline">
          <span className="task-id mono" title={`任务 ID：${task.id}`}>
            #{task.id}
          </span>
          <span className="task-subline-dot" aria-hidden="true">
            ·
          </span>
          <span className="task-domain" title={sourceUrl}>
            <Globe size={12} aria-hidden="true" />
            {formatDomain(sourceUrl) || "来源未知"}
          </span>
          <span className="task-subline-dot task-date" aria-hidden="true">
            ·
          </span>
          <span className="task-date" title={`入库时间：${formatDateTime(task.created_at)}`}>
            {formatDateTime(task.created_at)}
          </span>
        </div>
      </div>

      <div className="task-status">
        <span className={`status-pill status-${group}${busy ? " status-live" : ""}`}>
          <span className="status-dot" aria-hidden="true" />
          {statusLabel}
        </span>
        {progress ? (
          <div className="task-progress" title={task.job?.message || progress.label}>
            <div
              className={`progress-track${progress.percent === null ? " is-indeterminate" : ""}${
                progress.failed ? " is-failed" : ""
              }`}
              role="progressbar"
              aria-label={`${title} 下载进度`}
              aria-valuemin={0}
              aria-valuemax={100}
              aria-valuenow={progress.percent === null ? undefined : Math.round(progress.percent)}
            >
              <span style={progress.percent === null ? undefined : { width: `${progress.percent}%` }} />
            </div>
            <span className={`progress-label${progress.failed ? " is-failed" : ""}`}>{progress.label}</span>
          </div>
        ) : null}
        {showError ? (
          <span className="task-error" title={errorText}>
            {errorText}
          </span>
        ) : null}
      </div>

      <div className="task-metrics" aria-label="媒体规格">
        <span className="metric">
          <span className="metric-label">大小</span>
          <strong>{humanSize(task.size_bytes)}</strong>
        </span>
        <span className="metric">
          <span className="metric-label">时长</span>
          <strong>{humanDuration(task.duration)}</strong>
        </span>
        <span className="metric metric-segments">
          <span className="metric-label">分片</span>
          <strong>{isPlaylist ? formatNumber(task.segments) : "—"}</strong>
        </span>
      </div>

      <div className="task-actions">
        <button
          type="button"
          className="btn btn-primary btn-sm task-download-btn"
          disabled={downloadDisabled}
          title={downloadTitle}
          onClick={() => onDownload(task)}
        >
          <Download size={14} aria-hidden="true" />
          <span>下载</span>
        </button>
        <button
          type="button"
          className="icon-btn"
          title="查看任务详情与日志"
          aria-label={`查看 ${title} 的详情与日志`}
          onClick={() => onOpenDetail(task)}
        >
          <Info size={17} aria-hidden="true" />
        </button>
        <button
          type="button"
          className="icon-btn"
          title={canOpenFile ? "用系统默认程序打开成品" : "还没有可打开的成品"}
          aria-label={`播放 ${title} 的成品`}
          disabled={!canOpenFile}
          onClick={() => onOpenFile(task)}
        >
          <ExternalLink size={16} aria-hidden="true" />
        </button>
        <button
          type="button"
          className="icon-btn"
          title={canReveal ? "在文件管理器中定位" : "尚未生成输出文件"}
          aria-label={`在文件夹中定位 ${title}`}
          disabled={!canReveal}
          onClick={() => onReveal(task)}
        >
          <FolderOpen size={17} aria-hidden="true" />
        </button>
        <button
          type="button"
          className="icon-btn icon-btn-danger"
          title={busy ? "正在处理中，暂时不能删除" : "删除任务记录（不删除本地文件）"}
          aria-label={`删除任务 ${title}`}
          disabled={busy}
          onClick={() => onDelete(task)}
        >
          <Trash2 size={16} aria-hidden="true" />
        </button>
      </div>
    </article>
  );
}
