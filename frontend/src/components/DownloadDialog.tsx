import { AlertCircle, Download, FolderOpen, LoaderCircle, X } from "lucide-react";
import { type FormEvent, useEffect, useId, useState } from "react";
import { api, errorMessage } from "../lib/api";
import { KIND_LABELS, humanSize } from "../lib/format";
import type { Task, ToastTone } from "../lib/types";
import { Modal } from "./Modal";
import { Switch } from "./Switch";

interface DownloadDialogProps {
  task: Task | null;
  defaultOutputDir: string;
  keepSegmentsDefault: boolean;
  onClose: () => void;
  onStarted: () => void;
  notify: (message: string, tone?: ToastTone) => void;
}

export function DownloadDialog({
  task,
  defaultOutputDir,
  keepSegmentsDefault,
  onClose,
  onStarted,
  notify,
}: DownloadDialogProps) {
  const titleId = useId();
  const [outputDir, setOutputDir] = useState("");
  const [force, setForce] = useState(false);
  const [keepSegments, setKeepSegments] = useState(keepSegmentsDefault);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");

  useEffect(() => {
    if (!task) return;
    setOutputDir("");
    setForce(false);
    setKeepSegments(keepSegmentsDefault);
    setBusy(false);
    setError("");
  }, [task, keepSegmentsDefault]);

  function handleClose() {
    if (!busy) onClose();
  }

  async function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!task || busy) return;
    setBusy(true);
    setError("");
    try {
      await api.download(task.id, {
        force,
        keepSegments,
        outputDir: outputDir.trim(),
      });
      notify(`已开始下载：${task.title || task.id}`, "success");
      onStarted();
      onClose();
    } catch (caught) {
      setError(errorMessage(caught));
    } finally {
      setBusy(false);
    }
  }

  const title = task?.title || task?.url || "";

  return (
    <Modal open={Boolean(task)} onClose={handleClose} className="download-modal" labelledBy={titleId}>
      {task ? (
        <div className="download-dialog">
          <header className="dialog-header">
            <span className="dialog-icon" aria-hidden="true">
              <Download size={20} />
            </span>
            <div className="dialog-title-group">
              <h2 id={titleId}>下载任务</h2>
              <p title={title}>{title}</p>
            </div>
            <button
              type="button"
              className="icon-btn"
              aria-label="关闭下载设置"
              title="关闭"
              disabled={busy}
              onClick={handleClose}
            >
              <X size={18} aria-hidden="true" />
            </button>
          </header>

          <div className="dialog-task-meta">
            <span className="mono">#{task.id}</span>
            <span aria-hidden="true">·</span>
            <span>{KIND_LABELS[task.kind] ?? task.kind}</span>
            <span aria-hidden="true">·</span>
            <span>{humanSize(task.size_bytes)}</span>
          </div>

          <form className="download-form" onSubmit={handleSubmit}>
            <label className="dialog-field">
              <span className="dialog-label">
                输出目录 <small>仅本次有效，可选</small>
              </span>
              <span className="dialog-input-wrap">
                <FolderOpen size={17} aria-hidden="true" />
                <input
                  type="text"
                  value={outputDir}
                  placeholder="留空使用默认输出目录"
                  autoComplete="off"
                  spellCheck={false}
                  disabled={busy}
                  autoFocus
                  onChange={(event) => setOutputDir(event.target.value)}
                />
              </span>
              <span className="dialog-help">
                留空时保存到 <code>{defaultOutputDir || "默认 downloads 目录"}</code>
              </span>
            </label>

            <div className="dialog-switch-list">
              <div className={`dialog-switch-row${force ? " is-active" : ""}`}>
                <div>
                  <strong>重新下载</strong>
                  <p>忽略已完成状态，先清空该任务的工作分片，再从头开始。</p>
                </div>
                <Switch
                  checked={force}
                  disabled={busy}
                  label="重新下载"
                  onChange={setForce}
                />
              </div>
              <div className="dialog-switch-row">
                <div>
                  <strong>合并后保留分片</strong>
                  <p>保留 work 目录里的分片，便于排查或重试；关闭可节省磁盘空间。</p>
                </div>
                <Switch
                  checked={keepSegments}
                  disabled={busy}
                  label="合并后保留分片"
                  onChange={setKeepSegments}
                />
              </div>
            </div>

            {error ? (
              <div className="inline-alert inline-alert-danger" role="alert">
                <AlertCircle size={16} aria-hidden="true" />
                <span>{error}</span>
              </div>
            ) : null}

            <div className="modal-actions">
              <button type="button" className="btn btn-secondary" disabled={busy} onClick={handleClose}>
                取消
              </button>
              <button type="submit" className="btn btn-primary" disabled={busy}>
                {busy ? (
                  <LoaderCircle className="spin" size={16} aria-hidden="true" />
                ) : (
                  <Download size={16} aria-hidden="true" />
                )}
                {busy ? "正在开始…" : "开始下载"}
              </button>
            </div>
          </form>
        </div>
      ) : null}
    </Modal>
  );
}
