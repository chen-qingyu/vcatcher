import { CircleAlert, Trash2 } from "lucide-react";
import { useId } from "react";
import { Modal } from "./Modal";

export interface ConfirmRequest {
  title: string;
  description: string;
  confirmLabel?: string;
  cancelLabel?: string;
  tone?: "danger" | "primary";
  onConfirm: () => Promise<void> | void;
}

interface ConfirmDialogProps {
  request: ConfirmRequest | null;
  busy: boolean;
  error?: string | null;
  onCancel: () => void;
  onConfirm: () => void;
}

export function ConfirmDialog({ request, busy, error, onCancel, onConfirm }: ConfirmDialogProps) {
  const titleId = useId();
  const danger = request?.tone === "danger";
  return (
    <Modal
      open={Boolean(request)}
      onClose={() => {
        if (!busy) onCancel();
      }}
      labelledBy={titleId}
      className="confirm-modal"
    >
      {request ? (
        <div className="confirm-dialog">
          <div className={`confirm-icon${danger ? " confirm-icon-danger" : ""}`} aria-hidden="true">
            {danger ? <Trash2 size={22} /> : <CircleAlert size={22} />}
          </div>
          <h2 id={titleId}>{request.title}</h2>
          <p className="confirm-description">{request.description}</p>
          {error ? (
            <div className="inline-alert inline-alert-danger confirm-error" role="alert">
              <CircleAlert size={16} aria-hidden="true" />
              <span>{error}</span>
            </div>
          ) : null}
          <div className="modal-actions">
            <button type="button" className="btn btn-secondary" onClick={onCancel} disabled={busy}>
              {request.cancelLabel ?? "取消"}
            </button>
            <button
              type="button"
              className={`btn ${danger ? "btn-danger-solid" : "btn-primary"}`}
              onClick={onConfirm}
              disabled={busy}
            >
              {busy ? <span className="button-spinner" aria-hidden="true" /> : null}
              {busy ? "处理中…" : (request.confirmLabel ?? "确认")}
            </button>
          </div>
        </div>
      ) : null}
    </Modal>
  );
}
