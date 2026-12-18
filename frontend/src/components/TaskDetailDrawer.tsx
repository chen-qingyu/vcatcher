import {
  AlertCircle,
  Check,
  Copy,
  Download,
  ExternalLink,
  FileText,
  FolderOpen,
  Globe,
  Info,
  Link2,
  LoaderCircle,
  RefreshCw,
  ScrollText,
  ShieldAlert,
  Trash2,
  X,
} from "lucide-react";
import {
  type KeyboardEvent as ReactKeyboardEvent,
  useCallback,
  useEffect,
  useId,
  useRef,
  useState,
} from "react";
import { api, errorMessage } from "../lib/api";
import { copyText } from "../lib/clipboard";
import {
  KIND_LABELS,
  SOURCE_LABELS,
  STATUS_LABELS,
  formatDateTime,
  formatDomain,
  formatLogTime,
  formatNumber,
  humanDuration,
  humanSize,
} from "../lib/format";
import { isBusy, jobProgress, statusGroup } from "../lib/tasks";
import type {
  TaskDetailPayload,
  TaskStatus,
  ToastTone,
} from "../lib/types";
import { EmptyState } from "./EmptyState";
import { KindTile } from "./KindTile";
import { Modal } from "./Modal";

interface TaskDetailDrawerProps {
  taskId: string | null;
  onClose: () => void;
  onDownload: (task: TaskDetailPayload["task"]) => void;
  onOpenFile: (task: TaskDetailPayload["task"], notify?: (message: string, tone?: ToastTone) => void) => void | Promise<void>;
  onReveal: (task: TaskDetailPayload["task"], notify?: (message: string, tone?: ToastTone) => void) => void | Promise<void>;
  onDelete: (task: TaskDetailPayload["task"]) => void;
}

type DetailTab = "overview" | "logs";

function statusLabel(status: TaskStatus, queued: boolean): string {
  if (queued) return "排队中";
  return STATUS_LABELS[status] ?? status;
}

export function TaskDetailDrawer({
  taskId,
  onClose,
  onDownload,
  onOpenFile,
  onReveal,
  onDelete,
}: TaskDetailDrawerProps) {
  const baseId = useId();
  const titleId = `${baseId}-title`;
  const overviewTabId = `${baseId}-tab-overview`;
  const logsTabId = `${baseId}-tab-logs`;
  const overviewPanelId = `${baseId}-panel-overview`;
  const logsPanelId = `${baseId}-panel-logs`;

  const [payload, setPayload] = useState<TaskDetailPayload | null>(null);
  const [tab, setTab] = useState<DetailTab>("overview");
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [refreshNonce, setRefreshNonce] = useState(0);
  const [feedback, setFeedback] = useState<{ message: string; tone: ToastTone } | null>(null);
  const feedbackTimer = useRef<number | undefined>(undefined);

  const showFeedback = useCallback((message: string, tone: ToastTone = "success") => {
    setFeedback({ message, tone });
    if (feedbackTimer.current !== undefined) window.clearTimeout(feedbackTimer.current);
    feedbackTimer.current = window.setTimeout(
      () => {
        setFeedback(null);
        feedbackTimer.current = undefined;
      },
      tone === "error" ? 6000 : 3600,
    );
  }, []);

  useEffect(
    () => () => {
      if (feedbackTimer.current !== undefined) window.clearTimeout(feedbackTimer.current);
    },
    [],
  );

  useEffect(() => {
    setPayload(null);
    setTab("overview");
    setLoading(Boolean(taskId));
    setError(null);
    setFeedback(null);
  }, [taskId]);

  useEffect(() => {
    if (!taskId) return;
    let cancelled = false;
    let timer: number | undefined;

    async function load() {
      try {
        const data = await api.taskDetail(taskId as string);
        if (cancelled) return;
        setPayload(data);
        setError(null);
        setLoading(false);
      } catch (caught) {
        if (cancelled) return;
        setError(errorMessage(caught));
        setLoading(false);
      }
      if (!cancelled) timer = window.setTimeout(load, 1500);
    }

    void load();
    return () => {
      cancelled = true;
      if (timer !== undefined) window.clearTimeout(timer);
    };
  }, [taskId, refreshNonce]);

  const task = payload?.task ?? null;
  const logs = payload?.logs ?? [];
  const busy = task ? isBusy(task) : false;
  const group = task ? statusGroup(task) : null;
  const progress = task ? jobProgress(task) : null;
  const queued = task?.job?.status === "queued";
  const errorText = task?.error || (task?.job?.status === "failed" ? task.job.message : "");
  const canOpenFile = Boolean(task && task.status === "completed" && task.output_path);
  const canReveal = Boolean(task && (task.output_path || task.status === "completed"));
  const isPlaylist = task?.kind === "hls" || task?.kind === "dash";
  const activeJob = Boolean(task?.job && (task.job.status === "running" || task.job.status === "queued"));

  async function handleCopy(value: string, label: string) {
    const ok = await copyText(value);
    showFeedback(ok ? `已复制${label}` : "复制失败，请手动选择", ok ? "success" : "error");
  }

  function handleTabKeyDown(event: ReactKeyboardEvent<HTMLDivElement>) {
    if (event.key !== "ArrowLeft" && event.key !== "ArrowRight") return;
    event.preventDefault();
    const next: DetailTab = tab === "overview" ? "logs" : "overview";
    setTab(next);
    document.getElementById(next === "overview" ? overviewTabId : logsTabId)?.focus();
  }

  function switchTab(next: DetailTab) {
    setTab(next);
  }

  const overview = task ? (
    <div
      id={overviewPanelId}
      role="tabpanel"
      aria-labelledby={overviewTabId}
      className="drawer-tab-panel"
    >
      {activeJob ? (
        <section className="detail-progress-card" aria-label="下载进度">
          <div className="detail-progress-head">
            <span className="detail-progress-title">
              <LoaderCircle className="spin" size={16} aria-hidden="true" />
              {queued ? "排队等待下载" : task.status === "merging" ? "正在合并音视频" : "正在下载"}
            </span>
            <span className="detail-progress-value">{progress?.percent === null ? "" : progress ? `${progress.percent.toFixed(0)}%` : ""}</span>
          </div>
          <div
            className={`progress-track progress-track-lg${progress?.percent === null ? " is-indeterminate" : ""}`}
            role="progressbar"
            aria-label="任务下载进度"
            aria-valuemin={0}
            aria-valuemax={100}
            aria-valuenow={progress?.percent == null ? undefined : Math.round(progress.percent)}
          >
            <span style={progress?.percent == null ? undefined : { width: `${progress.percent}%` }} />
          </div>
          <div className="detail-progress-meta">
            <span>{progress?.label || task.job?.message || "下载中"}</span>
            {task.job?.message ? <span title={task.job.message}>{task.job.message}</span> : null}
          </div>
        </section>
      ) : null}

      {errorText ? (
        <div className="detail-error-box" role="note">
          <AlertCircle size={17} aria-hidden="true" />
          <div>
            <strong>任务没有完成</strong>
            <p>{errorText}</p>
          </div>
        </div>
      ) : null}

      <section className="detail-section" aria-labelledby={`${baseId}-file-info`}>
        <h3 id={`${baseId}-file-info`}>文件概况</h3>
        <dl className="detail-grid">
          <div>
            <dt>媒体类型</dt>
            <dd>
              {KIND_LABELS[task.kind] ?? task.kind}
              {task.mime ? <span className="detail-mime">{task.mime}</span> : null}
            </dd>
          </div>
          <div>
            <dt>文件大小</dt>
            <dd>{humanSize(task.size_bytes)}</dd>
          </div>
          <div>
            <dt>时长</dt>
            <dd>{humanDuration(task.duration)}</dd>
          </div>
          <div>
            <dt>分片数量</dt>
            <dd>{isPlaylist ? formatNumber(task.segments) : "—"}</dd>
          </div>
          <div>
            <dt>识别来源</dt>
            <dd>{SOURCE_LABELS[task.source] ?? task.source}</dd>
          </div>
          <div>
            <dt>保护 / 探针</dt>
            <dd>
              {task.drm || task.mse ? (
                <span className="detail-flags">
                  {task.drm ? (
                    <span className="mini-badge mini-badge-warn">
                      <ShieldAlert size={11} aria-hidden="true" />
                      DRM
                    </span>
                  ) : null}
                  {task.mse ? <span className="mini-badge">MSE</span> : null}
                </span>
              ) : (
                "未检测到特殊标记"
              )}
            </dd>
          </div>
          <div>
            <dt>入库时间</dt>
            <dd>{formatDateTime(task.created_at)}</dd>
          </div>
          <div>
            <dt>最近更新</dt>
            <dd>{formatDateTime(task.updated_at)}</dd>
          </div>
        </dl>
      </section>

      <section className="detail-section" aria-labelledby={`${baseId}-addresses`}>
        <h3 id={`${baseId}-addresses`}>来源地址</h3>
        <div className="detail-url-block">
          <div className="detail-url-head">
            <span>
              <Globe size={14} aria-hidden="true" />
              页面地址
            </span>
            {task.page_url ? (
              <button
                type="button"
                className="icon-btn icon-btn-sm"
                title="复制页面地址"
                aria-label="复制页面地址"
                onClick={() => void handleCopy(task.page_url, "页面地址")}
              >
                <Copy size={14} aria-hidden="true" />
              </button>
            ) : null}
          </div>
          <code>{task.page_url || "未记录页面地址"}</code>
        </div>
        <div className="detail-url-block">
          <div className="detail-url-head">
            <span>
              <Link2 size={14} aria-hidden="true" />
              媒体地址
            </span>
            <button
              type="button"
              className="icon-btn icon-btn-sm"
              title="复制媒体地址"
              aria-label="复制媒体地址"
              onClick={() => void handleCopy(task.url, "媒体地址")}
            >
              <Copy size={14} aria-hidden="true" />
            </button>
          </div>
          <code>{task.url}</code>
        </div>
      </section>

      <section className="detail-section" aria-labelledby={`${baseId}-local-output`}>
        <h3 id={`${baseId}-local-output`}>本地输出</h3>
        {task.output_path ? (
          <div className="output-path-box">
            <span className="output-path-icon" aria-hidden="true">
              <FolderOpen size={17} />
            </span>
            <code>{task.output_path}</code>
            <button
              type="button"
              className="icon-btn icon-btn-sm"
              title="复制输出文件路径"
              aria-label="复制输出文件路径"
              onClick={() => void handleCopy(task.output_path, "输出路径")}
            >
              <Copy size={14} aria-hidden="true" />
            </button>
          </div>
        ) : (
          <div className="output-path-empty">
            <FolderOpen size={16} aria-hidden="true" />
            <span>还没有生成输出文件{task.status === "completed" ? "，请稍后刷新。" : "。"}</span>
          </div>
        )}
      </section>

      <details className="technical-details">
        <summary>
          <span>
            <FileText size={15} aria-hidden="true" />
            技术信息
          </span>
          <span className="technical-hint">请求头与扩展元数据</span>
        </summary>
        <div className="technical-content">
          <div className="technical-label">已保存的请求头名称</div>
          {task.headers.length ? (
            <div className="header-chip-list">
              {task.headers.map((header) => (
                <code key={header}>{header}</code>
              ))}
            </div>
          ) : (
            <p className="muted-text">未记录额外请求头。</p>
          )}
          <div className="technical-label">扩展元数据（extra）</div>
          <pre>{JSON.stringify(task.extra ?? {}, null, 2)}</pre>
        </div>
      </details>
    </div>
  ) : null;

  const logsPanel = task ? (
    <div
      id={logsPanelId}
      role="tabpanel"
      aria-labelledby={logsTabId}
      className="drawer-tab-panel"
    >
      {logs.length > 0 ? (
        <>
          <div className="logs-toolbar">
            <span>
              <ScrollText size={14} aria-hidden="true" />
              共 {logs.length} 条 · 显示最近 200 条
            </span>
            <button
              type="button"
              className="btn btn-ghost btn-sm"
              onClick={() =>
                void handleCopy(
                  logs
                    .map((entry) => `${formatLogTime(entry.ts)}  ${entry.level.padEnd(6)}  ${entry.message}`)
                    .join("\n"),
                  "运行日志",
                )
              }
            >
              <Copy size={14} aria-hidden="true" />
              复制日志
            </button>
          </div>
          <ol className="log-list">
            {logs.map((entry, index) => {
              const level = entry.level.toLowerCase();
              return (
                <li key={`${entry.ts}-${index}`} className="log-item" data-level={level}>
                  <div className="log-meta">
                    <time>{formatLogTime(entry.ts)}</time>
                    <span className="log-level">{entry.level}</span>
                  </div>
                  <p className="log-message">{entry.message}</p>
                </li>
              );
            })}
          </ol>
        </>
      ) : (
        <EmptyState
          compact
          icon={<ScrollText size={28} />}
          title="还没有运行日志"
          description="任务开始下载、合并或遇到问题时，日志会记录在这里。"
        />
      )}
    </div>
  ) : null;

  return (
    <Modal open={Boolean(taskId)} onClose={onClose} className="drawer-modal" labelledBy={titleId}>
      {taskId ? (
        <div className="drawer-layout">
          <header className="drawer-header">
            <div className="drawer-top">
              <KindTile kind={task?.kind ?? "other"} large />
              <div className="drawer-heading">
                <span className="drawer-eyebrow">任务详情</span>
                <h2 id={titleId}>{task ? task.title || task.url : "正在读取任务…"}</h2>
                <p>
                  <span className="mono">#{taskId}</span>
                  {task ? (
                    <>
                      <span aria-hidden="true">·</span>
                      <span>{formatDomain(task.page_url || task.url) || "来源未知"}</span>
                    </>
                  ) : null}
                </p>
              </div>
              <button
                type="button"
                className="icon-btn drawer-close"
                aria-label="关闭任务详情"
                title="关闭（Esc）"
                onClick={onClose}
              >
                <X size={19} aria-hidden="true" />
              </button>
            </div>
            {task && group ? (
              <div className="drawer-summary-row">
                <span className={`status-pill status-${group}${busy ? " status-live" : ""}`}>
                  <span className="status-dot" aria-hidden="true" />
                  {statusLabel(task.status, queued)}
                </span>
                {task.downloadable ? (
                  <span className="drawer-summary-item">
                    <Check size={13} aria-hidden="true" />
                    可下载
                  </span>
                ) : (
                  <span className="drawer-summary-item drawer-summary-muted">无直接下载地址</span>
                )}
                {task.job?.status === "running" ? <span className="drawer-summary-live">进度自动刷新中</span> : null}
              </div>
            ) : null}
          </header>

          {error && task ? (
            <div className="inline-alert inline-alert-warning drawer-inline-alert" role="status">
              <AlertCircle size={15} aria-hidden="true" />
              <span>详情刷新失败，正在显示上一次读取的数据：{error}</span>
            </div>
          ) : null}

          <div className="drawer-tabs" role="tablist" aria-label="任务详情视图" onKeyDown={handleTabKeyDown}>
            <button
              type="button"
              role="tab"
              id={overviewTabId}
              aria-selected={tab === "overview"}
              aria-controls={overviewPanelId}
              tabIndex={tab === "overview" ? 0 : -1}
              className={`drawer-tab${tab === "overview" ? " is-active" : ""}`}
              onClick={() => switchTab("overview")}
            >
              <Info size={15} aria-hidden="true" />
              概览
            </button>
            <button
              type="button"
              role="tab"
              id={logsTabId}
              aria-selected={tab === "logs"}
              aria-controls={logsPanelId}
              tabIndex={tab === "logs" ? 0 : -1}
              className={`drawer-tab${tab === "logs" ? " is-active" : ""}`}
              onClick={() => switchTab("logs")}
            >
              <ScrollText size={15} aria-hidden="true" />
              运行日志
              {logs.length > 0 ? <span className="tab-count">{logs.length}</span> : null}
            </button>
          </div>

          <div className="drawer-body">
            {!task && loading ? (
              <div className="drawer-loading" role="status">
                <LoaderCircle className="spin" size={24} aria-hidden="true" />
                <span>正在读取详情与日志…</span>
              </div>
            ) : !task && error ? (
              <EmptyState
                icon={<AlertCircle size={29} />}
                title="读取详情失败"
                description={error}
                action={
                  <button
                    type="button"
                    className="btn btn-secondary"
                    onClick={() => {
                      setError(null);
                      setLoading(true);
                      setRefreshNonce((value) => value + 1);
                    }}
                  >
                    <RefreshCw size={15} aria-hidden="true" />
                    重试
                  </button>
                }
              />
            ) : tab === "overview" ? (
              overview
            ) : (
              logsPanel
            )}
          </div>

          {feedback ? (
            <div
              className={`drawer-feedback drawer-feedback-${feedback.tone}`}
              role="status"
            >
              <span className="drawer-feedback-icon" aria-hidden="true">
                {feedback.tone === "error" ? <AlertCircle size={15} /> : <Check size={15} />}
              </span>
              <span>{feedback.message}</span>
            </div>
          ) : null}

          {task ? (
            <footer className="drawer-footer">
              <button
                type="button"
                className="btn btn-primary"
                disabled={!task.downloadable || busy}
                title={!task.downloadable ? "该媒体没有可直接下载的地址" : busy ? "任务正在处理中" : "选择输出目录与下载选项"}
                onClick={() => onDownload(task)}
              >
                <Download size={16} aria-hidden="true" />
                {task.status === "completed" ? "下载选项" : "下载"}
              </button>
              <button
                type="button"
                className="btn btn-secondary"
                disabled={!canOpenFile}
                title={canOpenFile ? "用系统默认程序打开成品" : "还没有可打开的成品"}
                onClick={() => void onOpenFile(task, showFeedback)}
              >
                <ExternalLink size={15} aria-hidden="true" />
                打开成品
              </button>
              <button
                type="button"
                className="btn btn-secondary"
                disabled={!canReveal}
                title={canReveal ? "在文件管理器中定位" : "尚未生成输出文件"}
                onClick={() => void onReveal(task, showFeedback)}
              >
                <FolderOpen size={15} aria-hidden="true" />
                定位
              </button>
              <button
                type="button"
                className="icon-btn icon-btn-danger drawer-delete"
                disabled={busy}
                title={busy ? "正在处理中，暂时不能删除" : "删除任务记录（不删除本地文件）"}
                aria-label="删除任务记录"
                onClick={() => onDelete(task)}
              >
                <Trash2 size={17} aria-hidden="true" />
              </button>
            </footer>
          ) : null}
        </div>
      ) : null}
    </Modal>
  );
}
