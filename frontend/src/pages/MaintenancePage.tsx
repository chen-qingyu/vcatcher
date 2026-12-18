import {
  AlertCircle,
  CheckCircle2,
  CircleCheck,
  CircleX,
  Copy,
  Database,
  FolderOutput,
  HardDrive,
  Layers3,
  LoaderCircle,
  Monitor,
  RefreshCw,
  ScrollText,
  Server,
  ShieldCheck,
  Trash2,
  TriangleAlert,
  XCircle,
  type LucideIcon,
} from "lucide-react";
import { useEffect, useRef, useState } from "react";
import type { ConfirmRequest } from "../components/ConfirmDialog";
import { EmptyState } from "../components/EmptyState";
import { PageHeader } from "../components/PageHeader";
import { api, errorMessage } from "../lib/api";
import { copyText } from "../lib/clipboard";
import { humanSize } from "../lib/format";
import type {
  CleanPlan,
  ConfigPayload,
  DoctorPayload,
  ToastTone,
} from "../lib/types";

type Notify = (message: string, tone?: ToastTone) => void;

interface MaintenancePageProps {
  config: ConfigPayload | null;
  configLoading: boolean;
  configError: string | null;
  notify: Notify;
  requestConfirm: (request: ConfirmRequest) => void;
}

interface CleanFlags {
  failed: boolean;
  completed: boolean;
  everything: boolean;
}

const CLEAN_OPTIONS: {
  key: keyof CleanFlags;
  title: string;
  description: string;
  icon: LucideIcon;
  tone?: "danger";
}[] = [
  {
    key: "failed",
    title: "失败 / 跳过任务的分片",
    description: "签名仍有效时，失败任务的分片还能用于续传，因此默认保留。",
    icon: CircleX,
  },
  {
    key: "completed",
    title: "已完成任务的分片",
    description: "仅当合并后仍保留了分片时存在，成品文件不会受到影响。",
    icon: CircleCheck,
  },
  {
    key: "everything",
    title: "全部非活动目录",
    description: "清理除「正在下载」以外的所有工作目录，也包括尚未开始下载的任务。",
    icon: Layers3,
    tone: "danger",
  },
];

const PATH_ITEMS: { key: string; label: string; icon: LucideIcon }[] = [
  { key: "home", label: "数据目录", icon: HardDrive },
  { key: "output", label: "成品输出", icon: FolderOutput },
  { key: "work", label: "分片工作区", icon: Layers3 },
  { key: "db", label: "任务数据库", icon: Database },
  { key: "logs", label: "运行日志", icon: ScrollText },
  { key: "profile", label: "受控浏览器配置", icon: Monitor },
  { key: "proxy", label: "代理证书与状态", icon: ShieldCheck },
];

export function MaintenancePage({
  config,
  configLoading,
  configError,
  notify,
  requestConfirm,
}: MaintenancePageProps) {
  const [cleanFlags, setCleanFlags] = useState<CleanFlags>({
    failed: false,
    completed: false,
    everything: false,
  });
  const [plan, setPlan] = useState<CleanPlan | null>(null);
  const [planLoading, setPlanLoading] = useState(true);
  const [planError, setPlanError] = useState<string | null>(null);
  const [previewNonce, setPreviewNonce] = useState(0);
  const [cleaning, setCleaning] = useState(false);

  const [doctor, setDoctor] = useState<DoctorPayload | null>(null);
  const [doctorLoading, setDoctorLoading] = useState(false);
  const [doctorError, setDoctorError] = useState<string | null>(null);
  const doctorStarted = useRef(false);

  useEffect(() => {
    let cancelled = false;
    setPlanLoading(true);
    setPlanError(null);
    api
      .cleanPreview(cleanFlags)
      .then((nextPlan) => {
        if (!cancelled) setPlan(nextPlan);
      })
      .catch((error) => {
        if (!cancelled) {
          setPlanError(errorMessage(error));
          setPlan(null);
        }
      })
      .finally(() => {
        if (!cancelled) setPlanLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [cleanFlags.failed, cleanFlags.completed, cleanFlags.everything, previewNonce]);

  async function runDoctor() {
    if (doctorLoading) return;
    setDoctorLoading(true);
    setDoctorError(null);
    try {
      setDoctor(await api.doctor());
    } catch (error) {
      setDoctorError(errorMessage(error));
    } finally {
      setDoctorLoading(false);
    }
  }

  useEffect(() => {
    if (doctorStarted.current) return;
    doctorStarted.current = true;
    void runDoctor();
    // Only auto-run once when entering the maintenance view.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  function setFlag(key: keyof CleanFlags, checked: boolean) {
    setCleanFlags((current) => ({ ...current, [key]: checked }));
  }

  function handleClean() {
    if (!plan || !plan.remove.length || cleaning) return;
    const currentFlags = { ...cleanFlags };
    const removableCount = plan.remove.length;
    const bytes = plan.total_bytes;
    const allMode = currentFlags.everything;
    requestConfirm({
      title: `删除 ${removableCount} 个工作目录？`,
      description:
        `将释放约 ${humanSize(bytes)} 的磁盘空间。` +
        (allMode
          ? "这会清理除正在下载外的全部工作目录，操作无法撤销。"
          : "只会删除预览中列出的分片目录，已完成的成品文件不受影响。") +
        " 正在下载的目录永远不会被清理。",
      confirmLabel: "删除目录",
      tone: "danger",
      onConfirm: async () => {
        setCleaning(true);
        try {
          const result = await api.cleanApply(currentFlags);
          const failedCount = result.errors.length;
          const message =
            `已删除 ${result.removed.length} 个目录，释放 ${humanSize(result.bytes)}` +
            (failedCount ? `；${failedCount} 个目录删除失败，可重新扫描后再试` : "");
          notify(message, failedCount ? "error" : "success");
          setPreviewNonce((value) => value + 1);
        } finally {
          setCleaning(false);
        }
      },
    });
  }

  async function handleCopyPath(value: string, label: string) {
    const ok = await copyText(value);
    notify(ok ? `已复制${label}路径` : "复制失败，请手动选择路径", ok ? "success" : "error");
  }

  const doctorCounts = doctor
    ? {
        ok: doctor.checks.filter((check) => check.status === "ok").length,
        warn: doctor.checks.filter((check) => check.status === "warn").length,
        fail: doctor.checks.filter((check) => check.status === "fail").length,
      }
    : null;
  const otherCleanOptionsDisabled = cleanFlags.everything;

  return (
    <div className="page maintenance-page">
      <PageHeader
        eyebrow="维护"
        title="存储与环境"
        description="回收不再需要的分片、确认运行依赖，并查看任务库与本地面板使用的各个路径。"
      />

      <section className="card clean-card" aria-labelledby="clean-title">
        <header className="section-header">
          <div>
            <h2 id="clean-title">清理工作分片</h2>
            <p>
              分片保存在{" "}
              <code className="inline-code" title={plan?.work_root ?? config?.paths.work}>
                {plan?.work_root ?? config?.paths.work ?? "读取中…"}
              </code>
              。默认只回收「任务已不在数据库」的孤立目录。
            </p>
          </div>
          <button
            type="button"
            className="btn btn-secondary btn-sm"
            disabled={planLoading || cleaning}
            onClick={() => setPreviewNonce((value) => value + 1)}
          >
            {planLoading ? (
              <LoaderCircle className="spin" size={15} aria-hidden="true" />
            ) : (
              <RefreshCw size={15} aria-hidden="true" />
            )}
            重新扫描
          </button>
        </header>

        <div className="clean-options" role="group" aria-label="选择要清理的范围">
          {CLEAN_OPTIONS.map((option) => {
            const Icon = option.icon;
            const checked = cleanFlags[option.key];
            const disabled = option.key !== "everything" && otherCleanOptionsDisabled;
            return (
              <label
                key={option.key}
                className={`clean-option${checked ? " is-selected" : ""}${
                  disabled ? " is-disabled" : ""
                }${option.tone === "danger" ? " clean-option-danger" : ""}`}
              >
                <input
                  type="checkbox"
                  checked={checked}
                  disabled={disabled || cleaning}
                  onChange={(event) => setFlag(option.key, event.target.checked)}
                />
                <span className="clean-option-check" aria-hidden="true" />
                <span className="clean-option-icon" aria-hidden="true">
                  <Icon size={18} />
                </span>
                <span className="clean-option-copy">
                  <strong>{option.title}</strong>
                  <span>{option.description}</span>
                </span>
              </label>
            );
          })}
        </div>

        {planError ? (
          <div className="inline-alert inline-alert-danger" role="alert">
            <AlertCircle size={16} aria-hidden="true" />
            <span>预览失败：{planError}</span>
            <button type="button" className="text-btn" onClick={() => setPreviewNonce((value) => value + 1)}>
              重试
            </button>
          </div>
        ) : null}

        <div className="clean-result-panel" aria-live="polite">
          <div className="clean-result-copy">
            <span className="clean-result-kicker">清理预览</span>
            <h3>
              {planLoading
                ? "正在扫描工作目录…"
                : plan && plan.remove.length > 0
                  ? `可清理 ${plan.remove.length} 个目录`
                  : plan
                    ? "没有需要清理的目录"
                    : "暂时无法计算清理范围"}
            </h3>
            <p>
              {planLoading
                ? "正在统计每个目录占用的空间。"
                : plan
                  ? plan.remove.length > 0
                    ? `保留 ${plan.keep.length} 个目录，其中正在下载的任务永远不会被删除。`
                    : plan.keep.length > 0
                      ? `当前有 ${plan.keep.length} 个目录被保留，没有被选中的待清理项。`
                      : "工作目录目前是空的，没有可回收的分片。"
                  : "请查看错误信息后重新扫描。"}
            </p>
          </div>
          <div className="clean-result-stats">
            <div>
              <strong>{planLoading ? "…" : plan ? plan.remove.length : "—"}</strong>
              <span>可删除目录</span>
            </div>
            <div>
              <strong>{planLoading ? "…" : plan ? humanSize(plan.total_bytes) : "—"}</strong>
              <span>可释放空间</span>
            </div>
            <div>
              <strong>{planLoading ? "…" : plan ? plan.keep.length : "—"}</strong>
              <span>保留目录</span>
            </div>
          </div>
          <button
            type="button"
            className="btn btn-danger-soft clean-apply"
            disabled={planLoading || cleaning || !plan || plan.remove.length === 0}
            onClick={handleClean}
          >
            {cleaning ? (
              <LoaderCircle className="spin" size={16} aria-hidden="true" />
            ) : (
              <Trash2 size={16} aria-hidden="true" />
            )}
            {cleaning ? "正在清理…" : "执行清理"}
          </button>
        </div>

        {plan && plan.remove.length > 0 ? (
          <div className="clean-details">
            <div className="clean-details-head">
              <strong>待删除目录</strong>
              <span>{plan.remove.length} 项</span>
            </div>
            <ul className="clean-entry-list">
              {plan.remove.map((entry) => (
                <li key={entry.path || entry.id}>
                  <span className="clean-entry-id mono" title={entry.path}>
                    {entry.id}
                  </span>
                  <span className="clean-entry-reason">{entry.reason}</span>
                  <span className="clean-entry-size">{humanSize(entry.size)}</span>
                </li>
              ))}
            </ul>
          </div>
        ) : null}

        {plan && plan.keep.length > 0 ? (
          <details className="clean-keep">
            <summary>
              查看保留的 {plan.keep.length} 个目录
            </summary>
            <ul className="clean-entry-list">
              {plan.keep.map((entry) => (
                <li key={entry.path || `${entry.id}-${entry.reason}`}>
                  <span className="clean-entry-id mono" title={entry.path}>
                    {entry.id}
                  </span>
                  <span className="clean-entry-reason">{entry.reason}</span>
                  <span className="clean-entry-size">{humanSize(entry.size)}</span>
                </li>
              ))}
            </ul>
          </details>
        ) : null}
      </section>

      <div className="maintenance-grid">
        <section className="card doctor-card" aria-labelledby="doctor-title">
          <header className="section-header">
            <div>
              <h2 id="doctor-title">环境自检</h2>
              <p>检查 Python、ffmpeg、浏览器、代理、目录与任务库，出问题时先看这里。</p>
            </div>
            <button
              type="button"
              className="btn btn-secondary btn-sm"
              disabled={doctorLoading}
              onClick={() => void runDoctor()}
            >
              {doctorLoading ? (
                <LoaderCircle className="spin" size={15} aria-hidden="true" />
              ) : (
                <RefreshCw size={15} aria-hidden="true" />
              )}
              {doctorLoading ? "检查中…" : "重新检测"}
            </button>
          </header>

          {doctorError ? (
            <div className="inline-alert inline-alert-danger" role="alert">
              <AlertCircle size={16} aria-hidden="true" />
              <span>自检失败：{doctorError}</span>
            </div>
          ) : null}

          {doctor ? (
            <>
              <div className={`doctor-summary${doctor.ok ? " is-ok" : " is-fail"}`}>
                <span className="doctor-summary-icon" aria-hidden="true">
                  {doctor.ok ? <CheckCircle2 size={21} /> : <XCircle size={21} />}
                </span>
                <div>
                  <strong>{doctor.ok ? "环境可用，可以开始捕获" : "发现需要修复的问题"}</strong>
                  <span>
                    {doctorCounts?.ok ?? 0} 项正常
                    {(doctorCounts?.warn ?? 0) > 0 ? ` · ${doctorCounts?.warn} 项注意` : ""}
                    {(doctorCounts?.fail ?? 0) > 0 ? ` · ${doctorCounts?.fail} 项失败` : ""}
                  </span>
                </div>
              </div>
              <ul className="check-list">
                {doctor.checks.map((check) => {
                  const status = check.status === "ok" ? "ok" : check.status === "warn" ? "warn" : "fail";
                  const Icon = status === "ok" ? CircleCheck : status === "warn" ? TriangleAlert : CircleX;
                  const label = status === "ok" ? "正常" : status === "warn" ? "注意" : "失败";
                  return (
                    <li key={check.name} className={`check-item check-item-${status}`}>
                      <span className="check-icon" aria-hidden="true">
                        <Icon size={18} />
                      </span>
                      <div className="check-copy">
                        <strong>{check.name}</strong>
                        <p>{check.detail}</p>
                      </div>
                      <span className="check-badge">{label}</span>
                    </li>
                  );
                })}
              </ul>
            </>
          ) : doctorLoading ? (
            <div className="doctor-loading" role="status">
              <LoaderCircle className="spin" size={22} aria-hidden="true" />
              <span>正在检查本地运行环境…</span>
            </div>
          ) : !doctorError ? (
            <EmptyState
              compact
              icon={<Server size={26} />}
              title="还没有检测结果"
              description="点击「重新检测」检查 vcatcher 的运行环境。"
            />
          ) : null}
        </section>

        <section className="card paths-card" aria-labelledby="paths-title">
          <header className="section-header">
            <div>
              <h2 id="paths-title">本地路径</h2>
              <p>数据只保存在这台电脑上。</p>
            </div>
          </header>
          {config ? (
            <ul className="path-list">
              {PATH_ITEMS.map((item) => {
                const value = config.paths[item.key];
                if (!value) return null;
                const Icon = item.icon;
                return (
                  <li key={item.key} className="path-item">
                    <span className="path-icon" aria-hidden="true">
                      <Icon size={16} />
                    </span>
                    <div className="path-copy">
                      <strong>{item.label}</strong>
                      <code title={value}>{value}</code>
                    </div>
                    <button
                      type="button"
                      className="icon-btn"
                      title={`复制${item.label}路径`}
                      aria-label={`复制${item.label}路径`}
                      onClick={() => void handleCopyPath(value, item.label)}
                    >
                      <Copy size={15} aria-hidden="true" />
                    </button>
                  </li>
                );
              })}
              <li className="path-item">
                <span className="path-icon" aria-hidden="true">
                  <ScrollText size={16} />
                </span>
                <div className="path-copy">
                  <strong>配置文件</strong>
                  <code title={config.config_path}>{config.config_path}</code>
                </div>
                <button
                  type="button"
                  className="icon-btn"
                  title="复制配置文件路径"
                  aria-label="复制配置文件路径"
                  onClick={() => void handleCopyPath(config.config_path, "配置文件")}
                >
                  <Copy size={15} aria-hidden="true" />
                </button>
              </li>
            </ul>
          ) : configLoading ? (
            <div className="doctor-loading" role="status">
              <LoaderCircle className="spin" size={20} aria-hidden="true" />
              <span>正在读取本地路径…</span>
            </div>
          ) : (
            <div className="inline-alert inline-alert-warning" role="status">
              <AlertCircle size={16} aria-hidden="true" />
              <span>暂时读不到路径信息：{configError ?? "配置尚未加载"}</span>
            </div>
          )}
        </section>
      </div>
    </div>
  );
}
