import {
  AlertCircle,
  Archive,
  ArrowDown,
  ArrowUp,
  ChevronRight,
  Clapperboard,
  Download,
  FolderOpen,
  ListFilter,
  RefreshCw,
  Search,
  Trash2,
  X,
} from "lucide-react";
import { type ChangeEvent, useEffect, useMemo, useRef, useState } from "react";
import { EmptyState } from "../components/EmptyState";
import { PageHeader } from "../components/PageHeader";
import { TaskRow, type TaskActionHandlers } from "../components/TaskRow";
import { api, errorMessage } from "../lib/api";
import { KIND_LABELS, formatNumber } from "../lib/format";
import { hrefFor } from "../lib/route";
import {
  DEFAULT_THRESHOLDS,
  SORT_LABELS,
  STATUS_GROUP_LABELS,
  defaultDirection,
  filterTasks,
  groupCounts,
  qualifies,
  sortTasks,
  type SortDirection,
  type SortKey,
  type StatusGroup,
} from "../lib/tasks";
import type { MediaKind, TasksPayload, ToastTone } from "../lib/types";

type Notify = (message: string, tone?: ToastTone) => void;

interface TasksPageProps extends TaskActionHandlers {
  tasksData: TasksPayload | null;
  tasksError: string | null;
  initialParams: URLSearchParams;
  onRefreshTasks: () => void;
  onBulkDelete: (ids: string[]) => void;
  notify: Notify;
}

const GROUPS: StatusGroup[] = ["all", "pending", "active", "completed", "failed", "skipped"];
const SORT_KEYS: SortKey[] = ["created", "updated", "title", "kind", "status", "size", "segments", "duration", "id"];
const KIND_OPTIONS: (MediaKind | "")[] = ["", "hls", "dash", "mp4", "webm", "flv", "ts", "audio", "blob", "other"];

function parseGroup(raw: string | null): StatusGroup {
  if (raw && (GROUPS as string[]).includes(raw)) return raw as StatusGroup;
  if (raw === "ready" || raw === "discovered") return "pending";
  if (raw === "downloading" || raw === "merging") return "active";
  return "all";
}

interface SelectAllCheckboxProps {
  checked: boolean;
  indeterminate: boolean;
  onChange: (checked: boolean) => void;
  disabled: boolean;
}

function SelectAllCheckbox({ checked, indeterminate, onChange, disabled }: SelectAllCheckboxProps) {
  const ref = useRef<HTMLInputElement>(null);
  useEffect(() => {
    if (ref.current) ref.current.indeterminate = indeterminate;
  }, [indeterminate]);
  return (
    <label className="task-check task-check-head" title="全选或取消选择当前列出的较大媒体">
      <input
        ref={ref}
        type="checkbox"
        checked={checked}
        disabled={disabled}
        aria-label="全选当前列表中的较大媒体"
        onChange={(event) => onChange(event.target.checked)}
      />
      <span className="custom-checkbox" aria-hidden="true" />
    </label>
  );
}

export function TasksPage({
  tasksData,
  tasksError,
  initialParams,
  onRefreshTasks,
  onBulkDelete,
  notify,
  ...taskActions
}: TasksPageProps) {
  const [query, setQuery] = useState(() => initialParams.get("q") ?? "");
  const [group, setGroup] = useState<StatusGroup>(() => parseGroup(initialParams.get("status")));
  const [kind, setKind] = useState(() => initialParams.get("kind") ?? "");
  const [sortKey, setSortKey] = useState<SortKey>("created");
  const [sortDir, setSortDir] = useState<SortDirection>(-1);
  const [selected, setSelected] = useState<Set<string>>(new Set());
  const [ignoredOpen, setIgnoredOpen] = useState(false);
  const [pendingAll, setPendingAll] = useState(false);
  const [openingOutput, setOpeningOutput] = useState(false);
  const searchRef = useRef<HTMLInputElement>(null);

  const tasks = useMemo(() => tasksData?.tasks ?? [], [tasksData]);
  const thresholds = tasksData?.filter ?? DEFAULT_THRESHOLDS;
  const filtersActive = Boolean(query.trim() || group !== "all" || kind);

  const sorted = useMemo(() => {
    const filtered = filterTasks(tasks, { query, group, kind });
    return sortTasks(filtered, sortKey, sortDir);
  }, [tasks, query, group, kind, sortKey, sortDir]);
  const mainTasks = useMemo(() => sorted.filter((task) => qualifies(task, thresholds)), [sorted, thresholds]);
  const smallTasks = useMemo(() => sorted.filter((task) => !qualifies(task, thresholds)), [sorted, thresholds]);

  const tabCounts = useMemo(
    () => groupCounts(filterTasks(tasks, { query, group: "all", kind })),
    [tasks, query, kind],
  );

  useEffect(() => {
    const alive = new Set(tasks.map((task) => task.id));
    setSelected((current) => {
      const next = new Set([...current].filter((id) => alive.has(id)));
      return next.size === current.size ? current : next;
    });
  }, [tasks]);

  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      const target = event.target as HTMLElement | null;
      const tag = target?.tagName ?? "";
      const typing = tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT" || target?.isContentEditable;
      if (event.key === "/" && !typing && !event.ctrlKey && !event.metaKey && !event.altKey) {
        if (document.querySelector("dialog[open]")) return;
        event.preventDefault();
        searchRef.current?.focus();
      }
    };
    document.addEventListener("keydown", onKeyDown);
    return () => document.removeEventListener("keydown", onKeyDown);
  }, []);

  const visibleIds = mainTasks.map((task) => task.id);
  const pickedVisible = visibleIds.filter((id) => selected.has(id));
  const allChecked = visibleIds.length > 0 && pickedVisible.length === visibleIds.length;
  const someChecked = pickedVisible.length > 0 && pickedVisible.length < visibleIds.length;

  function toggleSelected(taskId: string) {
    setSelected((current) => {
      const next = new Set(current);
      if (next.has(taskId)) next.delete(taskId);
      else next.add(taskId);
      return next;
    });
  }

  function toggleSelectAll(checked: boolean) {
    setSelected((current) => {
      const next = new Set(current);
      for (const id of visibleIds) {
        if (checked) next.add(id);
        else next.delete(id);
      }
      return next;
    });
  }

  function clearFilters() {
    setQuery("");
    setGroup("all");
    setKind("");
  }

  function changeSortKey(next: SortKey) {
    setSortKey(next);
    setSortDir(defaultDirection(next));
  }

  async function handleDownloadPending() {
    if (pendingAll) return;
    setPendingAll(true);
    try {
      const data = await api.downloadPending();
      const failedCount = data.failed.length;
      let message = data.started.length ? `已接受 ${data.started.length} 个下载任务` : "没有待下载的任务";
      if (data.queued.length) message += `，其中 ${data.queued.length} 个排队中`;
      if (failedCount) message += `，${failedCount} 个无法启动`;
      notify(message, failedCount && !data.started.length ? "error" : "success");
      onRefreshTasks();
    } catch (error) {
      notify(errorMessage(error), "error");
    } finally {
      setPendingAll(false);
    }
  }

  async function handleOpenOutput() {
    if (openingOutput) return;
    setOpeningOutput(true);
    try {
      const data = await api.openOutputDir();
      notify(`已打开输出目录：${data.revealed}`, "success");
    } catch (error) {
      notify(errorMessage(error), "error");
    } finally {
      setOpeningOutput(false);
    }
  }

  function handleSortDirToggle() {
    setSortDir((current) => (current === 1 ? -1 : 1));
  }

  const primaryError = tasksError ? (
    <div className="inline-alert inline-alert-warning" role="status">
      <AlertCircle size={16} aria-hidden="true" />
      <span>任务列表刷新失败：{tasksError}</span>
      <button type="button" className="text-btn" onClick={onRefreshTasks}>
        立即重试
      </button>
    </div>
  ) : null;

  let content: React.ReactNode;
  if (!tasksData) {
    if (tasksError) {
      content = (
        <EmptyState
          icon={<AlertCircle size={30} />}
          title="任务列表暂时不可用"
          description={tasksError}
          action={
            <button type="button" className="btn btn-secondary" onClick={onRefreshTasks}>
              <RefreshCw size={15} aria-hidden="true" />
              重新加载
            </button>
          }
        />
      );
    } else {
      content = (
        <div className="task-skeleton-list task-skeleton-page" aria-label="正在加载任务">
          {[0, 1, 2, 3].map((item) => (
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
      );
    }
  } else if (tasks.length === 0 && !filtersActive) {
    content = (
      <EmptyState
        icon={<Clapperboard size={34} />}
        title="任务库还是空的"
        description="在受控浏览器里播放视频后，识别到的 HLS、DASH 或直链媒体都会整理在这里。"
        action={
          <a className="btn btn-primary" href={hrefFor("workbench")}>
            去工作台开始捕获
          </a>
        }
      />
    );
  } else if (sorted.length === 0) {
    content = (
      <EmptyState
        icon={<ListFilter size={30} />}
        title="没有符合条件的任务"
        description="换个关键词，或者调整状态与类型筛选后再看看。"
        action={
          <button type="button" className="btn btn-secondary" onClick={clearFilters}>
            <X size={15} aria-hidden="true" />
            清除全部筛选
          </button>
        }
      />
    );
  } else {
    content = (
      <>
        <div className="task-list library-list">
          <div className="task-list-head">
            <SelectAllCheckbox
              checked={allChecked}
              indeterminate={someChecked}
              onChange={toggleSelectAll}
              disabled={visibleIds.length === 0}
            />
            <span />
            <span>标题与来源</span>
            <span>状态与进度</span>
            <span>媒体规格</span>
            <span>操作</span>
          </div>
          {mainTasks.length === 0 ? (
            <div className="main-list-empty">当前筛选结果都是较小媒体，已收纳在下方。</div>
          ) : (
            mainTasks.map((task) => (
              <TaskRow
                key={task.id}
                task={task}
                selectable
                selected={selected.has(task.id)}
                onToggleSelect={toggleSelected}
                {...taskActions}
              />
            ))
          )}
        </div>

        {smallTasks.length > 0 ? (
          <section className="ignored-section" aria-label="较小媒体">
            <div className="ignored-header">
              <button
                type="button"
                className="ignored-toggle"
                aria-expanded={ignoredOpen}
                aria-controls="ignored-task-list"
                onClick={() => setIgnoredOpen((open) => !open)}
              >
                <ChevronRight className={`ignored-chevron${ignoredOpen ? " is-open" : ""}`} size={18} aria-hidden="true" />
                <span className="ignored-icon" aria-hidden="true">
                  <Archive size={17} />
                </span>
                <span className="ignored-copy">
                  <strong>较小媒体 · {smallTasks.length} 个</strong>
                  <span>
                    时长 &lt; {thresholds.min_seconds} 秒且大小 &lt; {thresholds.min_size_mb} MiB，不会自动下载，可随时手动处理。
                  </span>
                </span>
              </button>
              <button
                type="button"
                className="btn btn-ghost btn-sm text-danger"
                title="删除所有折叠任务记录；已下载的文件不会被删除"
                onClick={() => onBulkDelete(smallTasks.map((task) => task.id))}
              >
                <Trash2 size={14} aria-hidden="true" />
                清空折叠
              </button>
            </div>
            {ignoredOpen ? (
              <div className="ignored-body" id="ignored-task-list">
                <div className="ignored-list-head">
                  <span>标题与来源</span>
                  <span>状态与进度</span>
                  <span>媒体规格</span>
                  <span>操作</span>
                </div>
                <div className="task-list">
                  {smallTasks.map((task) => (
                    <TaskRow
                      key={task.id}
                      task={task}
                      selectable
                      selected={selected.has(task.id)}
                      onToggleSelect={toggleSelected}
                      {...taskActions}
                    />
                  ))}
                </div>
              </div>
            ) : null}
          </section>
        ) : null}
      </>
    );
  }

  return (
    <div className="page tasks-page">
      <PageHeader
        eyebrow="任务库"
        title="所有捕获记录"
        description="检索、下载和管理已识别的网页媒体；每条记录的详情、进度与运行日志都触手可及。"
        actions={
          <>
            <button
              type="button"
              className="btn btn-primary"
              disabled={pendingAll}
              title="把所有待下载或下载失败的任务加入队列"
              onClick={handleDownloadPending}
            >
              <Download size={16} aria-hidden="true" />
              {pendingAll ? "正在加入队列…" : "下载待下载"}
            </button>
            <button
              type="button"
              className="btn btn-secondary"
              disabled={openingOutput}
              onClick={handleOpenOutput}
            >
              <FolderOpen size={16} aria-hidden="true" />
              打开输出目录
            </button>
            <button
              type="button"
              className="icon-btn icon-btn-bordered"
              title="立即刷新任务列表（平时每秒自动刷新）"
              aria-label="立即刷新任务列表"
              onClick={onRefreshTasks}
            >
              <RefreshCw size={17} aria-hidden="true" />
            </button>
          </>
        }
      />

      {primaryError}

      <section className="card library-card" aria-label="任务列表">
        <div className="library-toolbar">
          <label className="search-field">
            <Search size={17} aria-hidden="true" />
            <span className="sr-only">搜索任务</span>
            <input
              ref={searchRef}
              type="search"
              value={query}
              placeholder="搜索 ID、标题、来源或媒体地址"
              autoComplete="off"
              aria-label="搜索任务"
              onChange={(event) => setQuery(event.target.value)}
              onKeyDown={(event) => {
                if (event.key === "Escape" && query) {
                  event.preventDefault();
                  setQuery("");
                }
              }}
            />
            {query ? (
              <button
                type="button"
                className="search-clear"
                aria-label="清空搜索"
                onClick={() => {
                  setQuery("");
                  searchRef.current?.focus();
                }}
              >
                <X size={15} aria-hidden="true" />
              </button>
            ) : (
              <kbd>/</kbd>
            )}
          </label>

          <label className="select-wrap toolbar-select">
            <span className="sr-only">媒体类型</span>
            <select
              aria-label="按媒体类型筛选"
              value={kind}
              onChange={(event: ChangeEvent<HTMLSelectElement>) => setKind(event.target.value)}
            >
              {KIND_OPTIONS.map((option) => (
                <option key={option || "all"} value={option}>
                  {option ? `${KIND_LABELS[option as MediaKind]} 类型` : "全部类型"}
                </option>
              ))}
            </select>
          </label>

          <span className="toolbar-spacer" />

          <label className="sort-field">
            <span>排序</span>
            <span className="select-wrap">
              <select
                aria-label="排序字段"
                value={sortKey}
                onChange={(event) => changeSortKey(event.target.value as SortKey)}
              >
                {SORT_KEYS.map((key) => (
                  <option key={key} value={key}>
                    {SORT_LABELS[key]}
                  </option>
                ))}
              </select>
            </span>
          </label>
          <button
            type="button"
            className="icon-btn icon-btn-bordered sort-direction"
            title={`当前${sortDir === 1 ? "升序" : "降序"}，点击切换`}
            aria-label={`切换排序方向，当前${sortDir === 1 ? "升序" : "降序"}`}
            onClick={handleSortDirToggle}
          >
            {sortDir === 1 ? <ArrowUp size={17} aria-hidden="true" /> : <ArrowDown size={17} aria-hidden="true" />}
          </button>
        </div>

        <div className="library-tabs-row">
          <div className="filter-tabs" role="group" aria-label="按状态筛选">
            {GROUPS.map((item) => (
              <button
                key={item}
                type="button"
                className={`filter-tab${group === item ? " is-active" : ""}`}
                aria-pressed={group === item}
                onClick={() => setGroup(item)}
              >
                <span>{STATUS_GROUP_LABELS[item]}</span>
                <span className="filter-count">{tabCounts[item]}</span>
              </button>
            ))}
          </div>
          <div className="library-result-meta">
            {tasksData ? (
              <span>
                {filtersActive
                  ? `筛选出 ${sorted.length} 个 / 共 ${tasks.length} 个`
                  : `共 ${formatNumber(tasks.length)} 个任务`}
              </span>
            ) : null}
            {filtersActive ? (
              <button type="button" className="text-btn" onClick={clearFilters}>
                清除筛选
              </button>
            ) : null}
          </div>
        </div>

        <div className="library-content">{content}</div>
      </section>

      {tasksData ? (
        <p className="library-foot">
          输出目录
          <span className="mono library-foot-path" title={tasksData.output_dir}>
            {tasksData.output_dir}
          </span>
        </p>
      ) : null}

      {selected.size > 0 ? (
        <div className="selection-bar" role="region" aria-label="批量操作">
          <span className="selection-count">
            已选 <strong>{selected.size}</strong> 项
          </span>
          <span className="selection-divider" aria-hidden="true" />
          <button
            type="button"
            className="selection-action selection-delete"
            onClick={() => onBulkDelete(Array.from(selected))}
          >
            <Trash2 size={15} aria-hidden="true" />
            删除记录
          </button>
          <button type="button" className="selection-action" onClick={() => setSelected(new Set())}>
            取消选择
          </button>
        </div>
      ) : null}
    </div>
  );
}
