import {
  AlertCircle,
  AudioLines,
  Download,
  FolderCog,
  LoaderCircle,
  LockKeyhole,
  Network,
  PanelTop,
  Radar,
  RefreshCw,
  Save,
  SlidersHorizontal,
  Undo2,
  type LucideIcon,
} from "lucide-react";
import { useEffect, useMemo, useState } from "react";
import type { ConfirmRequest } from "../components/ConfirmDialog";
import { EmptyState } from "../components/EmptyState";
import { PageHeader } from "../components/PageHeader";
import { Switch } from "../components/Switch";
import { api, errorMessage } from "../lib/api";
import { copyText } from "../lib/clipboard";
import {
  CONFIG_SECTIONS,
  SETTING_META,
  buildDraft,
  configSectionForPath,
  dirtySettingPaths,
  serializeDraft,
  settingLabel,
  type ConfigDraft,
  type ConfigSectionMeta,
  type DraftValue,
} from "../lib/config";
import type { ConfigPayload, ConfigValue, ToastTone } from "../lib/types";

type Notify = (message: string, tone?: ToastTone) => void;

interface ConfigPageProps {
  config: ConfigPayload | null;
  configError: string | null;
  configLoading: boolean;
  fetchConfig: (fromDisk?: boolean) => Promise<ConfigPayload>;
  notify: Notify;
  requestConfirm: (request: ConfirmRequest) => void;
}

const SECTION_ICONS: Record<ConfigSectionMeta["icon"], LucideIcon> = {
  folder: FolderCog,
  radar: Radar,
  network: Network,
  download: Download,
  waveform: AudioLines,
  panel: PanelTop,
};

interface ConfigFieldProps {
  path: string;
  meta: ConfigValue;
  value: DraftValue;
  disabled: boolean;
  onChange: (path: string, value: DraftValue) => void;
}

function ConfigField({ path, meta, value, disabled, onChange }: ConfigFieldProps) {
  const extra = SETTING_META[path];
  const label = settingLabel(path);
  const fieldId = `setting-${path.replaceAll(".", "-")}`;
  const help = meta.help + (meta.has_credentials ? " 当前显示的凭据已脱敏；不改动就不会写回原值。" : "");

  if (meta.type === "bool") {
    return (
      <div className="setting-row setting-row-switch">
        <div className="setting-info">
          <div className="setting-label-line">
            <label htmlFor={fieldId} className="setting-label">
              {label}
            </label>
            <code className="setting-key">{path}</code>
          </div>
          <p className="setting-help">{help}</p>
        </div>
        <Switch
          id={fieldId}
          checked={Boolean(value)}
          disabled={disabled}
          label={label}
          onChange={(checked) => onChange(path, checked)}
        />
      </div>
    );
  }

  const numeric = meta.type === "int" || meta.type === "float";
  const options = extra?.options ?? [];
  const currentText = String(value ?? "");
  const hasUnknownOption =
    Boolean(options.length) && !options.some((option) => option.value === currentText) && currentText !== "";

  return (
    <div className={`setting-row${extra?.wide ? " setting-row-wide" : ""}`}>
      <div className="setting-info">
        <div className="setting-label-line">
          <label htmlFor={fieldId} className="setting-label">
            {label}
          </label>
          <code className="setting-key">{path}</code>
          {meta.has_credentials ? (
            <span className="credential-badge">
              <LockKeyhole size={11} aria-hidden="true" />
              凭据已隐藏
            </span>
          ) : null}
        </div>
        <p className="setting-help">{help}</p>
      </div>
      <div className="setting-control">
        {options.length ? (
          <span className="select-wrap setting-select">
            <select
              id={fieldId}
              value={currentText}
              disabled={disabled}
              onChange={(event) => onChange(path, event.target.value)}
            >
              {hasUnknownOption ? <option value={currentText}>{currentText}</option> : null}
              {options.map((option) => (
                <option key={option.value} value={option.value}>
                  {option.label}
                </option>
              ))}
            </select>
          </span>
        ) : (
          <span className={`setting-input-wrap${extra?.unit ? " has-unit" : ""}`}>
            <input
              id={fieldId}
              type={numeric ? "number" : "text"}
              inputMode={numeric ? "decimal" : undefined}
              value={currentText}
              min={extra?.min}
              max={extra?.max}
              step={extra?.step ?? (numeric ? 1 : undefined)}
              placeholder={extra?.placeholder}
              autoComplete="off"
              spellCheck={false}
              disabled={disabled}
              onChange={(event) => onChange(path, event.target.value)}
            />
            {extra?.unit ? <span className="setting-unit">{extra.unit}</span> : null}
          </span>
        )}
      </div>
    </div>
  );
}

export function ConfigPage({
  config,
  configError,
  configLoading,
  fetchConfig,
  notify,
  requestConfirm,
}: ConfigPageProps) {
  const [draft, setDraft] = useState<ConfigDraft>({});
  const [working, setWorking] = useState(false);
  const [saveErrors, setSaveErrors] = useState<string[]>([]);
  const [activeSection, setActiveSection] = useState(CONFIG_SECTIONS[0]?.id ?? "general");

  useEffect(() => {
    if (config) setDraft(buildDraft(config.values));
  }, [config]);

  const dirtyPaths = useMemo(
    () => (config ? dirtySettingPaths(config.values, draft) : []),
    [config, draft],
  );
  const dirtyBySection = useMemo(() => {
    const counts: Record<string, number> = {};
    for (const path of dirtyPaths) {
      const section = configSectionForPath(path);
      counts[section] = (counts[section] ?? 0) + 1;
    }
    return counts;
  }, [dirtyPaths]);

  async function reloadFromDisk() {
    if (working) return;
    setWorking(true);
    setSaveErrors([]);
    try {
      await fetchConfig(true);
      notify("已从磁盘重新读取配置", "success");
    } catch (error) {
      notify(`读取配置失败：${errorMessage(error)}`, "error");
    } finally {
      setWorking(false);
    }
  }

  function handleReloadClick() {
    if (working) return;
    if (dirtyPaths.length) {
      requestConfirm({
        title: "放弃未保存的配置修改？",
        description: `当前有 ${dirtyPaths.length} 项修改尚未保存。重新从磁盘读取后，这些修改将被丢弃。`,
        confirmLabel: "重新读取",
        cancelLabel: "继续编辑",
        onConfirm: reloadFromDisk,
      });
      return;
    }
    void reloadFromDisk();
  }

  function handleDiscard() {
    if (!config || dirtyPaths.length === 0) return;
    requestConfirm({
      title: "撤销未保存的修改？",
      description: `将放弃 ${dirtyPaths.length} 项未保存的编辑，恢复为当前配置值。`,
      confirmLabel: "撤销修改",
      cancelLabel: "继续编辑",
      tone: "danger",
      onConfirm: () => {
        setDraft(buildDraft(config.values));
        setSaveErrors([]);
        notify("已撤销未保存的修改", "info");
      },
    });
  }

  async function handleSave() {
    if (!config || working) return;
    const paths = dirtyPaths;
    if (!paths.length) {
      notify("没有需要保存的修改", "info");
      return;
    }
    setWorking(true);
    setSaveErrors([]);
    let saved = 0;
    const errors: string[] = [];
    for (const path of paths) {
      const meta = config.values[path];
      if (!meta) continue;
      try {
        await api.saveConfig(path, serializeDraft(draft[path], meta.type));
        saved += 1;
      } catch (error) {
        errors.push(`${settingLabel(path)}：${errorMessage(error)}`);
      }
    }
    try {
      await fetchConfig(false);
    } catch (error) {
      errors.push(`已写入配置，但刷新页面数据失败：${errorMessage(error)}`);
    }
    setSaveErrors(errors);
    if (errors.length === 0) notify(`已保存 ${saved} 项配置`, "success");
    else if (saved > 0) notify(`已保存 ${saved} 项，${errors.length} 项未能保存`, "error");
    else notify(errors[0] ?? "保存配置失败", "error");
    setWorking(false);
  }

  function updateDraft(path: string, value: DraftValue) {
    setDraft((current) => ({ ...current, [path]: value }));
  }

  function scrollToSection(sectionId: string) {
    setActiveSection(sectionId);
    const target = document.getElementById(`config-section-${sectionId}`);
    target?.scrollIntoView({ behavior: "smooth", block: "start" });
  }

  async function copyConfigPath() {
    if (!config) return;
    const ok = await copyText(config.config_path);
    notify(ok ? "已复制配置文件路径" : "复制失败，请手动选择路径", ok ? "success" : "error");
  }

  const busy = working || configLoading;
  const headerActions = (
    <>
      <button
        type="button"
        className="btn btn-secondary"
        disabled={busy}
        onClick={handleReloadClick}
      >
        {working ? <LoaderCircle className="spin" size={16} aria-hidden="true" /> : <RefreshCw size={16} aria-hidden="true" />}
        重新加载
      </button>
      <button
        type="button"
        className="btn btn-primary"
        disabled={busy || !config || dirtyPaths.length === 0}
        onClick={handleSave}
      >
        {working ? <LoaderCircle className="spin" size={16} aria-hidden="true" /> : <Save size={16} aria-hidden="true" />}
        {dirtyPaths.length ? `保存更改 · ${dirtyPaths.length}` : "保存更改"}
      </button>
    </>
  );

  return (
    <div className="page config-page">
      <PageHeader
        eyebrow="设置"
        title="配置中心"
        description="调整捕获、下载与面板行为。每项改动都有说明，保存后直接写回本地配置文件。"
        actions={headerActions}
      />

      {configError && config ? (
        <div className="inline-alert inline-alert-warning" role="status">
          <AlertCircle size={16} aria-hidden="true" />
          <span>读取配置时出现问题：{configError}</span>
        </div>
      ) : null}

      {!config ? (
        configLoading ? (
          <div className="card config-loading" role="status">
            <LoaderCircle className="spin" size={22} aria-hidden="true" />
            <span>正在读取配置…</span>
          </div>
        ) : (
          <div className="card">
            <EmptyState
              icon={<AlertCircle size={30} />}
              title="暂时无法读取配置"
              description={configError ?? "本地面板没有返回配置数据。"}
              action={
                <button type="button" className="btn btn-secondary" disabled={working} onClick={() => void reloadFromDisk()}>
                  <RefreshCw size={15} aria-hidden="true" />
                  重新加载
                </button>
              }
            />
          </div>
        )
      ) : (
        <>
          {dirtyPaths.length > 0 ? (
            <div className="unsaved-banner" role="status">
              <span className="unsaved-copy">
                <span className="unsaved-dot" aria-hidden="true" />
                有 <strong>{dirtyPaths.length}</strong> 项修改尚未保存
              </span>
              <div className="unsaved-actions">
                <button type="button" className="btn btn-ghost btn-sm" disabled={working} onClick={handleDiscard}>
                  <Undo2 size={14} aria-hidden="true" />
                  撤销修改
                </button>
                <button type="button" className="btn btn-primary btn-sm" disabled={working} onClick={handleSave}>
                  {working ? <LoaderCircle className="spin" size={14} aria-hidden="true" /> : <Save size={14} aria-hidden="true" />}
                  立即保存
                </button>
              </div>
            </div>
          ) : null}

          {saveErrors.length > 0 ? (
            <div className="inline-alert inline-alert-danger" role="alert">
              <AlertCircle size={16} aria-hidden="true" />
              <div>
                <strong>部分配置未能保存</strong>
                <ul className="alert-list">
                  {saveErrors.map((message, index) => (
                    <li key={`${index}-${message}`}>{message}</li>
                  ))}
                </ul>
              </div>
            </div>
          ) : null}

          <div className="config-layout">
            <aside className="config-aside" aria-label="配置导航">
              <section className="card config-policy-card">
                <span className="aside-icon" aria-hidden="true">
                  <SlidersHorizontal size={18} />
                </span>
                <h2>修改何时生效？</h2>
                <p>
                  <code>capture.*</code> 与 <code>download.*</code> 在下次捕获或下载时生效；
                  <code>panel.*</code> 需要重启面板。
                </p>
                <p>也可以直接编辑配置文件，然后点击「重新加载」从磁盘读取。</p>
              </section>

              <nav className="card config-nav" aria-label="配置分组">
                <span className="config-nav-title">配置分组</span>
                {CONFIG_SECTIONS.map((section) => {
                  const Icon = SECTION_ICONS[section.icon];
                  const count = dirtyBySection[section.id] ?? 0;
                  return (
                    <button
                      key={section.id}
                      type="button"
                      className={`config-nav-link${activeSection === section.id ? " is-active" : ""}`}
                      onClick={() => scrollToSection(section.id)}
                    >
                      <span className="config-nav-icon" aria-hidden="true">
                        <Icon size={16} />
                      </span>
                      <span className="config-nav-label">{section.title}</span>
                      {count > 0 ? <span className="config-nav-count">{count}</span> : null}
                    </button>
                  );
                })}
              </nav>

              <section className="card config-file-card">
                <span className="config-file-title">配置文件</span>
                <code title={config.config_path}>{config.config_path}</code>
                <button type="button" className="btn btn-ghost btn-sm" onClick={copyConfigPath}>
                  复制路径
                </button>
              </section>
            </aside>

            <div className="config-sections">
              {CONFIG_SECTIONS.map((section) => {
                const entries = Object.entries(config.values).filter(
                  ([path]) => configSectionForPath(path) === section.id,
                );
                if (!entries.length) return null;
                const Icon = SECTION_ICONS[section.icon];
                const count = dirtyBySection[section.id] ?? 0;
                return (
                  <section
                    key={section.id}
                    id={`config-section-${section.id}`}
                    className="card config-section"
                    aria-labelledby={`config-heading-${section.id}`}
                  >
                    <header className="config-section-header">
                      <span className="config-section-icon" aria-hidden="true">
                        <Icon size={19} />
                      </span>
                      <div>
                        <div className="config-section-title-line">
                          <h2 id={`config-heading-${section.id}`}>{section.title}</h2>
                          {count > 0 ? <span className="changed-chip">{count} 项已修改</span> : null}
                        </div>
                        <p>{section.description}</p>
                      </div>
                    </header>
                    <div className="settings-list">
                      {entries.map(([path, meta]) => (
                        <ConfigField
                          key={path}
                          path={path}
                          meta={meta}
                          value={draft[path] ?? ""}
                          disabled={working}
                          onChange={updateDraft}
                        />
                      ))}
                    </div>
                  </section>
                );
              })}
            </div>
          </div>
        </>
      )}
    </div>
  );
}
