import {
  HardDrive,
  LayoutDashboard,
  LibraryBig,
  LoaderCircle,
  Moon,
  ShieldCheck,
  SlidersHorizontal,
  Sun,
  WifiOff,
  type LucideIcon,
} from "lucide-react";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Brand } from "./components/Brand";
import { ConfirmDialog, type ConfirmRequest } from "./components/ConfirmDialog";
import { DownloadDialog } from "./components/DownloadDialog";
import { TaskDetailDrawer } from "./components/TaskDetailDrawer";
import type { TaskActionHandlers } from "./components/TaskRow";
import { ToastViewport } from "./components/ToastViewport";
import { useTheme } from "./hooks/useTheme";
import { api, errorMessage } from "./lib/api";
import { hrefFor, useHashRoute } from "./lib/route";
import { summarizeCounts } from "./lib/tasks";
import type {
  CaptureSnapshot,
  ConfigPayload,
  HealthPayload,
  Task,
  TasksPayload,
  ToastItem,
  ToastTone,
  ViewId,
} from "./lib/types";
import { ConfigPage } from "./pages/ConfigPage";
import { MaintenancePage } from "./pages/MaintenancePage";
import { TasksPage } from "./pages/TasksPage";
import { WorkbenchPage } from "./pages/WorkbenchPage";

interface NavItem {
  id: ViewId;
  label: string;
  hint: string;
  icon: LucideIcon;
}

const NAV_ITEMS: NavItem[] = [
  { id: "workbench", label: "工作台", hint: "新建捕获与任务概览", icon: LayoutDashboard },
  { id: "tasks", label: "任务库", hint: "查看与管理全部任务", icon: LibraryBig },
  { id: "config", label: "配置", hint: "捕获、下载与面板设置", icon: SlidersHorizontal },
  { id: "maintenance", label: "维护", hint: "清理分片与环境自检", icon: HardDrive },
];

type Notify = (message: string, tone?: ToastTone) => void;

export default function App() {
  const { theme, toggleTheme } = useTheme();
  const route = useHashRoute();

  const [tasksData, setTasksData] = useState<TasksPayload | null>(null);
  const [tasksError, setTasksError] = useState<string | null>(null);
  const tasksInFlight = useRef(false);

  const [health, setHealth] = useState<HealthPayload | null>(null);
  const [healthError, setHealthError] = useState<string | null>(null);
  const healthInFlight = useRef(false);

  const [capture, setCapture] = useState<CaptureSnapshot | null>(null);
  const [captureError, setCaptureError] = useState<string | null>(null);
  const captureInFlight = useRef(false);

  const [config, setConfig] = useState<ConfigPayload | null>(null);
  const [configError, setConfigError] = useState<string | null>(null);
  const [configLoading, setConfigLoading] = useState(true);

  const [downloadTask, setDownloadTask] = useState<Task | null>(null);
  const [detailTaskId, setDetailTaskId] = useState<string | null>(null);
  const [confirmRequest, setConfirmRequest] = useState<ConfirmRequest | null>(null);
  const [confirmBusy, setConfirmBusy] = useState(false);
  const [confirmError, setConfirmError] = useState<string | null>(null);

  const [toasts, setToasts] = useState<ToastItem[]>([]);
  const toastId = useRef(0);
  const toastTimers = useRef(new Map<number, number>());

  const dismissToast = useCallback((id: number) => {
    const timer = toastTimers.current.get(id);
    if (timer !== undefined) window.clearTimeout(timer);
    toastTimers.current.delete(id);
    setToasts((current) => current.filter((toast) => toast.id !== id));
  }, []);

  const notify = useCallback(
    (message: string, tone: ToastTone = "success") => {
      const id = (toastId.current += 1);
      setToasts((current) => [...current.slice(-2), { id, message, tone }]);
      const timer = window.setTimeout(() => dismissToast(id), tone === "error" ? 6500 : 4200);
      toastTimers.current.set(id, timer);
    },
    [dismissToast],
  );

  useEffect(
    () => () => {
      for (const timer of toastTimers.current.values()) window.clearTimeout(timer);
      toastTimers.current.clear();
    },
    [],
  );

  const refreshTasks = useCallback(async () => {
    if (tasksInFlight.current) return;
    tasksInFlight.current = true;
    try {
      const data = await api.tasks();
      setTasksData(data);
      setTasksError(null);
    } catch (error) {
      setTasksError(errorMessage(error));
    } finally {
      tasksInFlight.current = false;
    }
  }, []);

  const refreshHealth = useCallback(async () => {
    if (healthInFlight.current) return;
    healthInFlight.current = true;
    try {
      const data = await api.health();
      setHealth(data);
      setHealthError(null);
    } catch (error) {
      setHealthError(errorMessage(error));
    } finally {
      healthInFlight.current = false;
    }
  }, []);

  const refreshCapture = useCallback(async (): Promise<CaptureSnapshot | null | undefined> => {
    if (captureInFlight.current) return undefined;
    captureInFlight.current = true;
    try {
      const data = await api.capture();
      setCapture(data.capture);
      setCaptureError(null);
      return data.capture;
    } catch (error) {
      setCaptureError(errorMessage(error));
      return undefined;
    } finally {
      captureInFlight.current = false;
    }
  }, []);

  const fetchConfig = useCallback(async (fromDisk = false) => {
    try {
      const data = fromDisk ? await api.reloadConfig() : await api.config();
      setConfig(data);
      setConfigError(null);
      return data;
    } catch (error) {
      setConfigError(errorMessage(error));
      throw error;
    }
  }, []);

  useEffect(() => {
    let active = true;
    setConfigLoading(true);
    fetchConfig(false)
      .catch(() => undefined)
      .finally(() => {
        if (active) setConfigLoading(false);
      });
    return () => {
      active = false;
    };
  }, [fetchConfig]);

  useEffect(() => {
    void refreshTasks();
    void refreshHealth();
    void refreshCapture();

    const tasksTimer = window.setInterval(() => {
      if (document.visibilityState !== "hidden") void refreshTasks();
    }, 1000);
    const healthTimer = window.setInterval(() => {
      if (document.visibilityState !== "hidden") void refreshHealth();
    }, 10000);
    const captureTimer = window.setInterval(() => {
      if (document.visibilityState !== "hidden") void refreshCapture();
    }, 1500);

    const onVisibilityChange = () => {
      if (document.visibilityState === "visible") {
        void refreshTasks();
        void refreshHealth();
        void refreshCapture();
      }
    };
    document.addEventListener("visibilitychange", onVisibilityChange);
    return () => {
      window.clearInterval(tasksTimer);
      window.clearInterval(healthTimer);
      window.clearInterval(captureTimer);
      document.removeEventListener("visibilitychange", onVisibilityChange);
    };
  }, [refreshCapture, refreshHealth, refreshTasks]);

  const wasCapturing = useRef(false);
  const capturingNow = capture?.state === "running";
  useEffect(() => {
    if (wasCapturing.current && !capturingNow) {
      void refreshTasks();
      void refreshHealth();
    }
    wasCapturing.current = capturingNow;
  }, [capturingNow, refreshHealth, refreshTasks]);

  useEffect(() => {
    window.scrollTo({ top: 0, behavior: "auto" });
  }, [route.view]);

  const summary = useMemo(() => (tasksData ? summarizeCounts(tasksData.counts) : null), [tasksData]);

  const requestConfirm = useCallback((request: ConfirmRequest) => {
    setConfirmError(null);
    setConfirmRequest(request);
  }, []);

  const handleOpenFile = useCallback(
    async (task: Task, notifier: Notify = notify) => {
      try {
        const data = await api.openTask(task.id);
        notifier(`已用系统默认程序打开：${data.opened}`, "success");
      } catch (error) {
        notifier(errorMessage(error), "error");
      }
    },
    [notify],
  );

  const handleReveal = useCallback(
    async (task: Task, notifier: Notify = notify) => {
      try {
        const data = await api.revealTask(task.id);
        notifier(
          data.revealed === data.folder
            ? `已打开目录：${data.folder}`
            : `已在文件管理器中定位：${data.revealed}`,
          "success",
        );
      } catch (error) {
        notifier(errorMessage(error), "error");
      }
    },
    [notify],
  );

  const requestDelete = useCallback(
    (task: Task) => {
      requestConfirm({
        title: "删除这条任务记录？",
        description:
          `「${task.title || task.url || task.id}」会从任务库中移除。\n` +
          "已下载的成品文件和分片都会保留；分片之后可在「维护 → 清理工作分片」中回收。",
        confirmLabel: "删除记录",
        tone: "danger",
        onConfirm: async () => {
          const result = await api.deleteTask(task.id);
          if (!result.deleted) throw new Error("任务不存在，可能已经被删除");
          setDetailTaskId((current) => (current === task.id ? null : current));
          notify("已删除任务记录", "success");
          await refreshTasks();
        },
      });
    },
    [notify, refreshTasks, requestConfirm],
  );

  const requestBulkDelete = useCallback(
    (ids: string[]) => {
      if (!ids.length) return;
      requestConfirm({
        title: `删除 ${ids.length} 条任务记录？`,
        description:
          "只会删除任务库中的记录，已下载的成品文件和分片都会保留。\n" +
          "正在下载或正在合并的任务会被自动跳过；之后可在「维护」里回收分片。",
        confirmLabel: "删除记录",
        tone: "danger",
        onConfirm: async () => {
          const data = await api.deleteTasks(ids);
          setDetailTaskId((current) =>
            current && data.deleted.includes(current) ? null : current,
          );
          const skipped = data.skipped.length;
          if (data.deleted.length === 0) {
            const reason = data.skipped[0]?.reason ?? "任务可能已被删除";
            notify(`没有删除任务：${reason}`, "error");
          } else if (skipped > 0) {
            notify(
              `已删除 ${data.deleted.length} 条，${skipped} 条被跳过（${data.skipped[0]?.reason ?? "正在处理"}）`,
              "info",
            );
          } else {
            notify(`已删除 ${data.deleted.length} 条任务记录`, "success");
          }
          await refreshTasks();
        },
      });
    },
    [notify, refreshTasks, requestConfirm],
  );

  async function handleConfirm() {
    if (!confirmRequest || confirmBusy) return;
    setConfirmBusy(true);
    setConfirmError(null);
    try {
      await confirmRequest.onConfirm();
      setConfirmRequest(null);
      setConfirmError(null);
    } catch (error) {
      setConfirmError(errorMessage(error));
    } finally {
      setConfirmBusy(false);
    }
  }

  const taskHandlers: TaskActionHandlers = useMemo(
    () => ({
      onOpenDetail: (task) => setDetailTaskId(task.id),
      onDownload: (task) => setDownloadTask(task),
      onOpenFile: (task) => void handleOpenFile(task),
      onReveal: (task) => void handleReveal(task),
      onDelete: requestDelete,
    }),
    [handleOpenFile, handleReveal, requestDelete],
  );

  const keepSegmentsDefault = Boolean(config?.values["general.keep_segments"]?.value);
  const defaultOutputDir = tasksData?.output_dir ?? config?.paths.output ?? "";
  const activeCapture = capture?.state === "running";
  const capturing = activeCapture || Boolean(health?.capturing);

  const healthState = healthError ? "error" : health ? (capturing ? "live" : "ok") : "loading";
  const healthTitle = healthError
    ? "本机服务连接中断"
    : capturing
      ? "正在捕获媒体"
      : "本机服务运行中";
  const healthSubtitle = healthError
    ? "将自动重试连接"
    : health
      ? `v${health.version} · 仅本机访问`
      : "正在连接…";

  function renderView() {
    switch (route.view) {
      case "workbench":
        return (
          <WorkbenchPage
            key="workbench"
            tasksData={tasksData}
            tasksError={tasksError}
            capture={capture}
            captureError={captureError}
            config={config}
            onRefreshTasks={() => void refreshTasks()}
            onRefreshCapture={refreshCapture}
            onCaptureChange={setCapture}
            notify={notify}
            {...taskHandlers}
          />
        );
      case "tasks":
        return (
          <TasksPage
            key={`tasks:${route.params.toString()}`}
            tasksData={tasksData}
            tasksError={tasksError}
            initialParams={route.params}
            onRefreshTasks={() => void refreshTasks()}
            onBulkDelete={requestBulkDelete}
            notify={notify}
            {...taskHandlers}
          />
        );
      case "config":
        return (
          <ConfigPage
            config={config}
            configError={configError}
            configLoading={configLoading}
            fetchConfig={fetchConfig}
            notify={notify}
            requestConfirm={requestConfirm}
          />
        );
      case "maintenance":
        return (
          <MaintenancePage
            config={config}
            configLoading={configLoading}
            configError={configError}
            notify={notify}
            requestConfirm={requestConfirm}
          />
        );
    }
  }

  return (
    <div className="app-shell">
      <aside className="sidebar">
        <Brand />

        <div className="sidebar-section-label">导航</div>
        <nav className="sidebar-nav" aria-label="主导航">
          {NAV_ITEMS.map((item) => {
            const Icon = item.icon;
            const active = route.view === item.id;
            return (
              <a
                key={item.id}
                className={`nav-link${active ? " is-active" : ""}`}
                href={hrefFor(item.id)}
                aria-current={active ? "page" : undefined}
                title={`${item.label} · ${item.hint}`}
              >
                <span className="nav-icon" aria-hidden="true">
                  <Icon size={18} />
                </span>
                <span className="nav-label">{item.label}</span>
                {item.id === "workbench" && activeCapture ? (
                  <span className="nav-live-indicator" title="捕获会话进行中" aria-hidden="true">
                    <span className="nav-live-dot" />
                    进行中
                  </span>
                ) : null}
                {item.id === "tasks" && summary && summary.all > 0 ? (
                  <span className="nav-count" title={`共 ${summary.all} 个任务`} aria-hidden="true">
                    {summary.all > 999 ? "999+" : summary.all}
                  </span>
                ) : null}
                {item.id === "maintenance" && summary && summary.failed > 0 && !active ? (
                  <span className="nav-alert-dot" title={`${summary.failed} 个失败任务`} aria-hidden="true" />
                ) : null}
              </a>
            );
          })}
        </nav>

        <div className="sidebar-spacer" />

        <div className="sidebar-foot">
          <div className={`local-status-card ${healthState}`} title={healthError ?? healthTitle}>
            <span className="local-status-icon" aria-hidden="true">
              {healthError ? (
                <WifiOff size={17} />
              ) : healthState === "loading" ? (
                <LoaderCircle className="spin" size={17} />
              ) : (
                <ShieldCheck size={17} />
              )}
            </span>
            <span className="local-status-copy">
              <strong>{healthTitle}</strong>
              <small>{healthSubtitle}</small>
            </span>
            <span className="local-status-dot" aria-hidden="true" />
          </div>
          <button
            type="button"
            className="theme-toggle"
            aria-label={theme === "dark" ? "切换到浅色主题" : "切换到深色主题"}
            title={theme === "dark" ? "切换到浅色主题" : "切换到深色主题"}
            onClick={toggleTheme}
          >
            {theme === "dark" ? <Sun size={17} aria-hidden="true" /> : <Moon size={17} aria-hidden="true" />}
            <span className="theme-label">{theme === "dark" ? "浅色主题" : "深色主题"}</span>
            <kbd>主题</kbd>
          </button>
        </div>
      </aside>

      <div className="app-main">
        <header className="mobile-topbar">
          <Brand />
          <div className="mobile-topbar-actions">
            <span className={`topbar-status ${healthState}`} title={healthTitle}>
              <span className="topbar-status-dot" aria-hidden="true" />
              {capturing ? "捕获中" : healthError ? "离线" : "本机"}
            </span>
            <button
              type="button"
              className="icon-btn mobile-theme-btn"
              aria-label={theme === "dark" ? "切换到浅色主题" : "切换到深色主题"}
              onClick={toggleTheme}
            >
              {theme === "dark" ? <Sun size={19} aria-hidden="true" /> : <Moon size={19} aria-hidden="true" />}
            </button>
          </div>
        </header>

        <main className="app-content" id="main-content">
          {renderView()}
        </main>
      </div>

      <nav className="mobile-nav" aria-label="移动端主导航">
        {NAV_ITEMS.map((item) => {
          const Icon = item.icon;
          const active = route.view === item.id;
          return (
            <a
              key={item.id}
              href={hrefFor(item.id)}
              className={`mobile-nav-link${active ? " is-active" : ""}`}
              aria-current={active ? "page" : undefined}
            >
              <span className="mobile-nav-icon" aria-hidden="true">
                <Icon size={20} />
                {item.id === "workbench" && activeCapture ? <span className="mobile-nav-live" /> : null}
              </span>
              <span>{item.label}</span>
            </a>
          );
        })}
      </nav>

      <DownloadDialog
        task={downloadTask}
        defaultOutputDir={defaultOutputDir}
        keepSegmentsDefault={keepSegmentsDefault}
        onClose={() => setDownloadTask(null)}
        onStarted={() => void refreshTasks()}
        notify={notify}
      />

      <TaskDetailDrawer
        taskId={detailTaskId}
        onClose={() => setDetailTaskId(null)}
        onDownload={(task) => setDownloadTask(task)}
        onOpenFile={handleOpenFile}
        onReveal={handleReveal}
        onDelete={requestDelete}
      />

      <ConfirmDialog
        request={confirmRequest}
        busy={confirmBusy}
        error={confirmError}
        onCancel={() => {
          if (!confirmBusy) {
            setConfirmRequest(null);
            setConfirmError(null);
          }
        }}
        onConfirm={() => void handleConfirm()}
      />

      <ToastViewport toasts={toasts} onDismiss={dismissToast} />
    </div>
  );
}
