import {
  Activity,
  AlertCircle,
  Archive,
  ArrowRight,
  ArrowUpRight,
  Check,
  CircleAlert,
  CircleCheck,
  CircleHelp,
  Download,
  ExternalLink,
  EyeOff,
  LibraryBig,
  Link2,
  LoaderCircle,
  Monitor,
  MousePointerClick,
  Network,
  Play,
  RadioTower,
  ScanSearch,
  ShieldCheck,
  Square,
  Timer,
  X,
} from "lucide-react";
import { type FormEvent, useEffect, useRef, useState } from "react";
import { CaptureFeed } from "../components/CaptureFeed";
import { EmptyState } from "../components/EmptyState";
import { InfoTip } from "../components/InfoTip";
import { TaskRow, type TaskActionHandlers } from "../components/TaskRow";
import { api, errorMessage } from "../lib/api";
import { humanElapsed } from "../lib/format";
import { hrefFor } from "../lib/route";
import {
  DEFAULT_THRESHOLDS,
  qualifies,
  sortRecent,
  summarizeCounts,
} from "../lib/tasks";
import type {
  CaptureRequest,
  CaptureSnapshot,
  ConfigPayload,
  TasksPayload,
  ToastTone,
} from "../lib/types";

type PendingAction = "start" | "open" | "arm" | "stop" | null;
type Notify = (message: string, tone?: ToastTone) => void;

interface CaptureForm {
  url: string;
  seconds: string;
  channel: string;
  headless: boolean;
  useProxy: boolean;
  autoDownload: boolean;
}

interface WorkbenchPageProps extends TaskActionHandlers {
  tasksData: TasksPayload | null;
  tasksError: string | null;
  capture: CaptureSnapshot | null;
  captureError: string | null;
  config: ConfigPayload | null;
  onRefreshTasks: () => void;
  onRefreshCapture: () => Promise<CaptureSnapshot | null | undefined>;
  onCaptureChange: (capture: CaptureSnapshot | null) => void;
  notify: Notify;
}

const BROWSER_NAMES: Record<string, string> = {
  msedge: "Edge",
  chrome: "Chrome",
  chromium: "Chromium",
};

function initialForm(): CaptureForm {
  return {
    url: "",
    seconds: "",
    channel: "",
    headless: false,
    useProxy: true,
    autoDownload: false,
  };
}

export function WorkbenchPage({
  tasksData,
  tasksError,
  capture,
  captureError,
  config,
  onRefreshTasks,
  onRefreshCapture,
  onCaptureChange,
  notify,
  ...taskActions
}: WorkbenchPageProps) {
  const [form, setForm] = useState<CaptureForm>(initialForm);
  const [pending, setPending] = useState<PendingAction>(null);
  const [urlError, setUrlError] = useState("");
  const [secondsError, setSecondsError] = useState("");
  const [showHelp, setShowHelp] = useState(false);
  const urlInputRef = useRef<HTMLInputElement>(null);
  const defaultsApplied = useRef(false);

  useEffect(() => {
    if (!config || defaultsApplied.current) return;
    defaultsApplied.current = true;
    const value = (path: string) => config.values[path]?.value;
    setForm((current) => ({
      ...current,
      headless: value("capture.headless") === undefined ? current.headless : Boolean(value("capture.headless")),
      useProxy:
        value("capture.proxy.enabled") === undefined
          ? current.useProxy
          : Boolean(value("capture.proxy.enabled")),
      autoDownload:
        value("capture.auto_download") === undefined
          ? current.autoDownload
          : Boolean(value("capture.auto_download")),
    }));
  }, [config]);

  const running = capture?.state === "running";
  const armed = Boolean(capture?.armed);
  const locked = Boolean(running) || pending !== null;
  const thresholds = tasksData?.filter ?? DEFAULT_THRESHOLDS;
  const summary = tasksData ? summarizeCounts(tasksData.counts) : null;
  const qualified = tasksData ? tasksData.tasks.filter((task) => qualifies(task, thresholds)) : [];
  const recent = sortRecent(qualified, 5);
  const smallCount = tasksData ? tasksData.tasks.length - qualified.length : 0;

  const configuredChannel = String(config?.values["capture.channel"]?.value ?? "msedge");
  const configuredSeconds = config?.values["capture.listen_seconds"]?.value;
  const secondsPlaceholder = configuredSeconds !== undefined && configuredSeconds !== null
    ? String(configuredSeconds).replace(/\.0$/, "")
    : "3600";

  let statusLabel = "未开始";
  let statusTone = "idle";
  if (capture) {
    if (capture.state === "running") {
      statusLabel = armed ? "正在识别" : "浏览器已就绪";
      statusTone = armed ? "active" : "waiting";
    } else if (capture.state === "finished") {
      statusLabel = "上次会话已结束";
      statusTone = "completed";
    } else if (capture.state === "failed") {
      statusLabel = "会话异常";
      statusTone = "failed";
    } else {
      statusLabel = "未开始";
    }
  }

  const captureMeta = capture
    ? [
        humanElapsed(capture.elapsed),
        `识别 ${capture.task_ids.length} 个`,
        capture.auto_download ? "自动下载已开启" : "",
      ]
        .filter(Boolean)
        .join(" · ")
    : "填写网页地址，开始第一次本地捕获";

  function validateUrl(): string | null {
    const raw = form.url.trim();
    if (!raw) {
      setUrlError("请先填写网页地址");
      urlInputRef.current?.focus();
      return null;
    }
    if (!/^https?:\/\//i.test(raw)) {
      setUrlError("网页地址需以 http:// 或 https:// 开头");
      urlInputRef.current?.focus();
      return null;
    }
    const secondsRaw = form.seconds.trim();
    if (secondsRaw) {
      const seconds = Number(secondsRaw);
      if (!Number.isFinite(seconds) || seconds <= 0) {
        setSecondsError("监听时长需为大于 0 的秒数");
        return null;
      }
    }
    setUrlError("");
    setSecondsError("");
    return raw;
  }

  function buildPayload(url: string, openOnly: boolean): CaptureRequest {
    const payload: CaptureRequest = {
      url,
      headless: form.headless,
      use_proxy: form.useProxy,
      auto_download: form.autoDownload,
      open_only: openOnly,
    };
    if (form.channel) payload.channel = form.channel;
    const secondsRaw = form.seconds.trim();
    if (secondsRaw) payload.seconds = Number(secondsRaw);
    return payload;
  }

  async function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (pending) return;
    if (running && !armed) {
      setPending("arm");
      try {
        const data = await api.armCapture();
        onCaptureChange(data.capture);
        notify("已开始识别，请在受控浏览器中播放视频", "success");
        await onRefreshCapture();
      } catch (error) {
        notify(errorMessage(error), "error");
      } finally {
        setPending(null);
      }
      return;
    }
    if (running && armed) return;
    const url = validateUrl();
    if (!url) return;
    setPending("start");
    try {
      const data = await api.startCapture(buildPayload(url, false));
      onCaptureChange(data.capture);
      notify("已启动捕获，请在受控浏览器中播放视频", "success");
      await onRefreshCapture();
    } catch (error) {
      notify(errorMessage(error), "error");
    } finally {
      setPending(null);
    }
  }

  async function handleOpenBrowser() {
    if (pending || running) return;
    const url = validateUrl();
    if (!url) return;
    setPending("open");
    try {
      const data = await api.startCapture(buildPayload(url, true));
      onCaptureChange(data.capture);
      notify("浏览器已打开；登录并找到视频页后，回来点「开始识别」", "success");
      await onRefreshCapture();
    } catch (error) {
      notify(errorMessage(error), "error");
    } finally {
      setPending(null);
    }
  }

  async function handleStop() {
    if (pending || !running) return;
    setPending("stop");
    try {
      await api.stopCapture();
      notify("正在停止会话；已开始的自动下载会先收尾", "info");
      await onRefreshCapture();
    } catch (error) {
      notify(errorMessage(error), "error");
    } finally {
      setPending(null);
    }
  }

  const statCards = [
    {
      key: "all",
      label: "全部任务",
      value: summary?.all ?? null,
      hint: summary?.pending ? `${summary.pending} 个待下载` : "完整捕获记录",
      icon: LibraryBig,
      tone: "brand",
      href: hrefFor("tasks"),
    },
    {
      key: "active",
      label: "正在处理",
      value: summary?.active ?? null,
      hint: summary?.active ? "下载与合并进行中" : "当前没有进行中的任务",
      icon: Activity,
      tone: "blue",
      href: hrefFor("tasks", { status: "active" }),
    },
    {
      key: "completed",
      label: "已完成",
      value: summary?.completed ?? null,
      hint: summary?.completed ? "成品已保存到本地" : "完成的成品会出现在这里",
      icon: CircleCheck,
      tone: "green",
      href: hrefFor("tasks", { status: "completed" }),
    },
    {
      key: "failed",
      label: "需要关注",
      value: summary?.failed ?? null,
      hint: summary?.failed ? "查看失败原因并重试" : "没有失败任务",
      icon: CircleAlert,
      tone: summary?.failed ? "red" : "slate",
      href: hrefFor("tasks", { status: "failed" }),
    },
  ];

  return (
    <div className="page workbench-page">
      <section className="hero" aria-labelledby="hero-title">
        <div className="hero-copy">
          <span className="hero-eyebrow">
            <ShieldCheck size={14} aria-hidden="true" />
            仅在本机运行 · 数据不离开设备
          </span>
          <h1 id="hero-title">
            把喜欢的网页视频，
            <br />
            <span className="hero-gradient-text">稳稳收进本地。</span>
          </h1>
          <p>在受控浏览器里照常播放，自动识别 HLS、DASH 与直链媒体，整理成可离线播放的成品。</p>
        </div>
        <div className="hero-art" aria-hidden="true">
          <div className="hero-glow" />
          <div className="hero-orbit hero-orbit-outer" />
          <div className="hero-orbit hero-orbit-inner" />
          <div className="hero-core">
            <Play size={36} fill="currentColor" strokeWidth={0} />
          </div>
          <div className="hero-chip hero-chip-hls">
            <RadioTower size={14} />
            <span>HLS · 1080p</span>
          </div>
          <div className="hero-chip hero-chip-done">
            <span className="hero-chip-check">
              <Check size={12} strokeWidth={3} />
            </span>
            <span>已归档</span>
          </div>
          <div className="hero-chip hero-chip-format">
            <span className="hero-chip-dot" />
            MP4
          </div>
        </div>
      </section>

      <section className="card capture-card" aria-labelledby="capture-title">
        <header className="capture-header">
          <div className="capture-heading">
            <span className="capture-heading-icon" aria-hidden="true">
              <ScanSearch size={20} />
            </span>
            <div>
              <h2 id="capture-title">新建捕获</h2>
              <p>粘贴网页地址，在受控浏览器中播放视频即可自动识别。</p>
            </div>
          </div>
          <div className="capture-header-meta">
            <span className={`status-pill capture-status status-${statusTone}`}>
              <span className="status-dot" aria-hidden="true" />
              {statusLabel}
            </span>
            <span className="capture-meta-text" title={capture?.url || undefined}>
              {captureMeta}
            </span>
            <button
              type="button"
              className="btn btn-ghost btn-sm capture-help-btn"
              aria-expanded={showHelp}
              aria-controls="capture-help"
              onClick={() => setShowHelp((open) => !open)}
            >
              <CircleHelp size={15} aria-hidden="true" />
              {showHelp ? "收起说明" : "使用说明"}
            </button>
          </div>
        </header>

        <form className="capture-form" onSubmit={handleSubmit} noValidate>
          <div className="capture-url-row">
            <label className={`url-input${urlError ? " has-error" : ""}`}>
              <span className="url-input-icon" aria-hidden="true">
                <Link2 size={19} />
              </span>
              <span className="sr-only">网页 URL</span>
              <input
                ref={urlInputRef}
                id="capture-url"
                type="url"
                inputMode="url"
                autoComplete="off"
                spellCheck={false}
                placeholder="https://example.com/watch"
                value={form.url}
                disabled={running}
                aria-invalid={Boolean(urlError)}
                aria-describedby={urlError ? "capture-url-error" : undefined}
                onChange={(event) => {
                  setForm((current) => ({ ...current, url: event.target.value }));
                  if (urlError) setUrlError("");
                }}
              />
              {form.url && !running ? (
                <button
                  type="button"
                  className="url-clear"
                  aria-label="清空网页地址"
                  onClick={() => {
                    setForm((current) => ({ ...current, url: "" }));
                    setUrlError("");
                    urlInputRef.current?.focus();
                  }}
                >
                  <X size={15} aria-hidden="true" />
                </button>
              ) : null}
            </label>
            <button
              type="submit"
              className="btn btn-primary btn-lg capture-submit"
              disabled={pending !== null || Boolean(running && armed)}
            >
              {pending === "start" || pending === "arm" ? (
                <LoaderCircle className="spin" size={18} aria-hidden="true" />
              ) : (
                <Play size={17} fill="currentColor" aria-hidden="true" />
              )}
              {pending === "start"
                ? "正在启动…"
                : pending === "arm"
                  ? "正在识别…"
                  : running && !armed
                    ? "开始识别"
                    : "开始捕获"}
            </button>
          </div>
          {urlError ? (
            <p id="capture-url-error" className="field-error" role="alert">
              <AlertCircle size={14} aria-hidden="true" />
              {urlError}
            </p>
          ) : null}

          <div className="capture-controls">
            <label className="compact-field">
              <span>
                <Monitor size={14} aria-hidden="true" />
                浏览器
              </span>
              <span className="select-wrap">
                <select
                  aria-label="浏览器通道"
                  value={form.channel}
                  disabled={locked}
                  onChange={(event) => setForm((current) => ({ ...current, channel: event.target.value }))}
                >
                  <option value="">按配置（{BROWSER_NAMES[configuredChannel] ?? configuredChannel}）</option>
                  <option value="msedge">Microsoft Edge</option>
                  <option value="chrome">Google Chrome</option>
                  <option value="chromium">Chromium（自带）</option>
                </select>
              </span>
            </label>

            <label className="compact-field compact-field-seconds">
              <span>
                <Timer size={14} aria-hidden="true" />
                监听时长
              </span>
              <span className={`input-with-unit${secondsError ? " has-error" : ""}`}>
                <input
                  type="number"
                  inputMode="numeric"
                  min={1}
                  step={1}
                  placeholder={secondsPlaceholder}
                  value={form.seconds}
                  disabled={locked}
                  aria-label="监听时长（秒）"
                  aria-invalid={Boolean(secondsError)}
                  onChange={(event) => {
                    setForm((current) => ({ ...current, seconds: event.target.value }));
                    if (secondsError) setSecondsError("");
                  }}
                />
                <span>秒</span>
              </span>
            </label>

            <div className="capture-toggles" role="group" aria-label="捕获选项">
              <div className="capture-option">
                <label className="option-toggle">
                  <input
                    type="checkbox"
                    checked={form.autoDownload}
                    disabled={locked}
                    onChange={(event) =>
                      setForm((current) => ({ ...current, autoDownload: event.target.checked }))
                    }
                  />
                  <span className="option-toggle-pill">
                    <Download size={14} aria-hidden="true" />
                    <span>自动下载</span>
                    <span className="mini-switch" aria-hidden="true">
                      <i />
                    </span>
                  </span>
                </label>
                <InfoTip
                  label="自动下载说明"
                  text={`时长 ≥ ${thresholds.min_seconds} 秒或大小 ≥ ${thresholds.min_size_mb} MiB 的媒体会自动下载；更小的收在任务库里，可随时手动下载。DRM 与直播流不会自动下载。`}
                />
              </div>
              <div className="capture-option">
                <label className="option-toggle">
                  <input
                    type="checkbox"
                    checked={form.useProxy}
                    disabled={locked}
                    onChange={(event) =>
                      setForm((current) => ({ ...current, useProxy: event.target.checked }))
                    }
                  />
                  <span className="option-toggle-pill">
                    <Network size={14} aria-hidden="true" />
                    <span>代理抓包</span>
                    <span className="mini-switch" aria-hidden="true">
                      <i />
                    </span>
                  </span>
                </label>
                <InfoTip
                  label="代理抓包说明"
                  text="让受控浏览器经过本机 mitmproxy 与上游代理，补获 CDP 看不到的请求。没有可用的 Clash 时会自动切换直连。"
                />
              </div>
              <div className="capture-option">
                <label className="option-toggle">
                  <input
                    type="checkbox"
                    checked={form.headless}
                    disabled={locked}
                    onChange={(event) =>
                      setForm((current) => ({ ...current, headless: event.target.checked }))
                    }
                  />
                  <span className="option-toggle-pill">
                    <EyeOff size={14} aria-hidden="true" />
                    <span>无头模式</span>
                    <span className="mini-switch" aria-hidden="true">
                      <i />
                    </span>
                  </span>
                </label>
                <InfoTip
                  label="无头模式说明"
                  text="不显示浏览器窗口，在后台运行。需要登录、过验证码或站点风控严格时建议关闭。"
                />
              </div>
            </div>

            <div className="capture-extra-actions">
              <button
                type="button"
                className="btn btn-secondary btn-sm"
                disabled={pending !== null || Boolean(running)}
                title="只打开受控浏览器，先登录或寻找视频页，不开始监听网络"
                onClick={handleOpenBrowser}
              >
                {pending === "open" ? (
                  <LoaderCircle className="spin" size={15} aria-hidden="true" />
                ) : (
                  <ExternalLink size={15} aria-hidden="true" />
                )}
                仅打开浏览器
              </button>
              <button
                type="button"
                className="btn btn-ghost btn-sm capture-stop"
                disabled={pending !== null || !running}
                title="结束会话并关闭浏览器；已经开始下载的任务会继续完成"
                onClick={handleStop}
              >
                {pending === "stop" ? (
                  <LoaderCircle className="spin" size={15} aria-hidden="true" />
                ) : (
                  <Square size={13} fill="currentColor" aria-hidden="true" />
                )}
                停止
              </button>
            </div>
          </div>
          {secondsError ? (
            <p className="field-error" role="alert">
              <AlertCircle size={14} aria-hidden="true" />
              {secondsError}
            </p>
          ) : null}
        </form>

        {showHelp ? (
          <div className="capture-help-panel" id="capture-help">
            <div className="capture-help-step">
              <span className="help-step-icon" aria-hidden="true">
                <MousePointerClick size={17} />
              </span>
              <div>
                <strong>先打开，或直接识别</strong>
                <p>直接点「开始捕获」会立刻打开浏览器并监听；想先登录，就点「仅打开浏览器」。</p>
              </div>
            </div>
            <div className="capture-help-step">
              <span className="help-step-icon" aria-hidden="true">
                <Play size={17} />
              </span>
              <div>
                <strong>照常播放视频</strong>
                <p>在受控浏览器里登录、跳转、播放。识别结果和自动下载进度会实时出现在下方动态里。</p>
              </div>
            </div>
            <div className="capture-help-step">
              <span className="help-step-icon" aria-hidden="true">
                <Archive size={17} />
              </span>
              <div>
                <strong>下载会自动收尾</strong>
                <p>点「停止」或关闭浏览器结束会话；已开始的自动下载会继续跑完，不会丢任务。</p>
              </div>
            </div>
          </div>
        ) : null}

        {captureError ? (
          <div className="inline-alert" role="status">
            <AlertCircle size={16} aria-hidden="true" />
            <span>捕获状态暂时无法刷新：{captureError}</span>
          </div>
        ) : null}
        {capture?.error ? (
          <div className="inline-alert inline-alert-danger" role="alert">
            <CircleAlert size={16} aria-hidden="true" />
            <span>{capture.error}</span>
          </div>
        ) : null}
        {capture ? <CaptureFeed events={capture.events} /> : null}
      </section>

      {tasksError ? (
        <div className="inline-alert inline-alert-warning" role="status">
          <AlertCircle size={16} aria-hidden="true" />
          <span>任务列表刷新失败：{tasksError}</span>
          <button type="button" className="text-btn" onClick={onRefreshTasks}>
            重试
          </button>
        </div>
      ) : null}

      <section className="stat-grid" aria-label="任务概览">
        {statCards.map((card) => {
          const Icon = card.icon;
          return (
            <a key={card.key} className={`stat-card stat-${card.tone}`} href={card.href}>
              <span className="stat-icon" aria-hidden="true">
                <Icon size={19} />
              </span>
              <span className="stat-copy">
                <span className="stat-label">{card.label}</span>
                <strong className="stat-value">{card.value === null ? "—" : card.value}</strong>
                <span className="stat-hint">{card.hint}</span>
              </span>
              <ArrowUpRight className="stat-arrow" size={17} aria-hidden="true" />
            </a>
          );
        })}
      </section>

      <section className="card recent-card" aria-labelledby="recent-title">
        <header className="section-header">
          <div>
            <h2 id="recent-title">最近任务</h2>
            <p>
              {summary?.active
                ? `${summary.active} 个任务正在处理，已优先展示在上方；其余按入库时间排列。`
                : "按最近入库时间展示，点击标题可查看完整详情与日志。"}
            </p>
          </div>
          <a className="btn btn-secondary btn-sm" href={hrefFor("tasks")}>
            查看全部任务
            <ArrowRight size={15} aria-hidden="true" />
          </a>
        </header>

        {!tasksData ? (
          tasksError ? (
            <EmptyState
              compact
              icon={<AlertCircle size={26} />}
              title="暂时读不到任务"
              description="本地面板连接可能刚刚中断，稍后会自动重试。"
              action={
                <button type="button" className="btn btn-secondary" onClick={onRefreshTasks}>
                  立即重试
                </button>
              }
            />
          ) : (
            <div className="task-skeleton-list" aria-label="正在加载任务">
              {[0, 1, 2].map((item) => (
                <div className="task-skeleton" key={item}>
                  <span className="skeleton skeleton-tile" />
                  <span className="skeleton-lines">
                    <span className="skeleton skeleton-title" />
                    <span className="skeleton skeleton-subtitle" />
                  </span>
                  <span className="skeleton skeleton-pill" />
                  <span className="skeleton skeleton-metric" />
                </div>
              ))}
            </div>
          )
        ) : recent.length === 0 ? (
          tasksData.tasks.length === 0 ? (
            <EmptyState
              icon={<ClapperboardIcon />}
              title="还没有捕获任务"
              description="在上方粘贴一个视频网页地址，点「开始捕获」，识别到的媒体会出现在这里。"
              action={
                <button
                  type="button"
                  className="btn btn-primary"
                  onClick={() => urlInputRef.current?.focus()}
                >
                  <Play size={15} fill="currentColor" aria-hidden="true" />
                  开始第一次捕获
                </button>
              }
            />
          ) : (
            <EmptyState
              compact
              icon={<Archive size={26} />}
              title="较小的媒体已自动收纳"
              description={`当前 ${smallCount} 个媒体低于自动下载阈值，已折叠在任务库里，仍可随时手动下载。`}
              action={
                <a className="btn btn-secondary" href={hrefFor("tasks")}>
                  前往任务库
                  <ArrowRight size={15} aria-hidden="true" />
                </a>
              }
            />
          )
        ) : (
          <div className="task-list recent-list">
            <div className="task-list-head" aria-hidden="true">
              <span />
              <span />
              <span>标题与来源</span>
              <span>状态与进度</span>
              <span>媒体规格</span>
              <span>操作</span>
            </div>
            {recent.map((task) => (
              <TaskRow key={task.id} task={task} {...taskActions} />
            ))}
          </div>
        )}
        {tasksData && smallCount > 0 && recent.length > 0 ? (
          <footer className="recent-footer">
            <Archive size={14} aria-hidden="true" />
            另有 {smallCount} 个较小媒体收在任务库中
            <a href={hrefFor("tasks")}>查看</a>
          </footer>
        ) : null}
      </section>
    </div>
  );
}

function ClapperboardIcon() {
  return (
    <svg viewBox="0 0 48 48" width="48" height="48" fill="none" aria-hidden="true">
      <rect x="7" y="17" width="34" height="23" rx="7" stroke="currentColor" strokeWidth="2.2" />
      <path d="M8.5 19 12 9.5l7 3-3.4 9.2M21 13.6l7 3-3.4 9.1M33.5 16.9 38 15l2.1 5.2" stroke="currentColor" strokeWidth="2.2" strokeLinejoin="round" />
      <path d="M21 24.2v9l8-4.5z" fill="currentColor" />
    </svg>
  );
}
