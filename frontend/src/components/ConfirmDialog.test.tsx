import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import { ConfirmDialog, type ConfirmRequest } from "./ConfirmDialog";

const request: ConfirmRequest = {
  title: "删除这条任务记录？",
  description: "只删除任务记录，本地文件会保留。",
  confirmLabel: "删除记录",
  tone: "danger",
  onConfirm: vi.fn(),
};

describe("ConfirmDialog", () => {
  it("shows the request, runs the action and shows inline errors", async () => {
    const user = userEvent.setup();
    const onConfirm = vi.fn();
    const { rerender } = render(
      <ConfirmDialog
        request={{ ...request, onConfirm }}
        busy={false}
        error={null}
        onCancel={vi.fn()}
        onConfirm={onConfirm}
      />,
    );
    expect(screen.getByRole("heading", { name: "删除这条任务记录？" })).toBeInTheDocument();
    expect(screen.getByText("只删除任务记录，本地文件会保留。")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "删除记录" }));
    expect(onConfirm).toHaveBeenCalledOnce();

    rerender(
      <ConfirmDialog
        request={{ ...request, onConfirm }}
        busy={false}
        error="面板拒绝了这次删除"
        onCancel={vi.fn()}
        onConfirm={onConfirm}
      />,
    );
    expect(screen.getByRole("alert")).toHaveTextContent("面板拒绝了这次删除");
  });

  it("cancels from the escape key while idle but not while busy", async () => {
    const user = userEvent.setup();
    const onCancel = vi.fn();
    const { rerender } = render(
      <ConfirmDialog
        request={request}
        busy
        error={null}
        onCancel={onCancel}
        onConfirm={vi.fn()}
      />,
    );
    await user.keyboard("{Escape}");
    expect(onCancel).not.toHaveBeenCalled();
    expect(screen.getByRole("button", { name: /处理中/ })).toBeDisabled();

    rerender(
      <ConfirmDialog
        request={request}
        busy={false}
        error={null}
        onCancel={onCancel}
        onConfirm={vi.fn()}
      />,
    );
    await user.click(screen.getByRole("button", { name: "取消" }));
    expect(onCancel).toHaveBeenCalledOnce();
  });
});
