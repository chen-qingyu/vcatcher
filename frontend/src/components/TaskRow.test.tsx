import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import { makeTask } from "../test/fixtures";
import { TaskRow, type TaskActionHandlers } from "./TaskRow";

function handlers(): TaskActionHandlers {
  return {
    onOpenDetail: vi.fn(),
    onDownload: vi.fn(),
    onOpenFile: vi.fn(),
    onReveal: vi.fn(),
    onDelete: vi.fn(),
  };
}

describe("TaskRow", () => {
  it("shows live progress and blocks conflicting actions while downloading", async () => {
    const actions = handlers();
    const task = makeTask({
      title: "山海之间 · 第 01 集",
      kind: "hls",
      status: "downloading",
      size_bytes: 1_932_735_283,
      segments: 892,
      duration: 2684,
      mse: true,
      job: {
        task_id: "a1b2c3d4e5",
        status: "running",
        message: "正在下载分片",
        bytes_done: 621_000_000,
        bytes_total: 1_932_735_283,
        completed: 247,
        total: 892,
        started_at: 0,
        finished_at: null,
      },
    });
    render(<TaskRow task={task} {...actions} />);

    expect(screen.getByText("山海之间 · 第 01 集")).toBeInTheDocument();
    expect(screen.getByText("下载中")).toBeInTheDocument();
    expect(screen.getByText("247/892 · 28%")).toBeInTheDocument();
    expect(screen.getByRole("progressbar")).toHaveAttribute("aria-valuenow", "28");
    expect(screen.getByText("MSE")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /下载/ })).toBeDisabled();
    expect(screen.getByRole("button", { name: /删除任务/ })).toBeDisabled();
    expect(screen.getByRole("button", { name: /查看.*详情与日志/ })).toBeEnabled();
  });

  it("keeps file actions available for a completed task", async () => {
    const user = userEvent.setup();
    const actions = handlers();
    const task = makeTask({
      title: "夜航船",
      status: "completed",
      output_path: "C:\\Media\\downloads\\夜航船.mp4",
    });
    const openFile = vi.fn();
    const reveal = vi.fn();
    render(
      <TaskRow
        task={task}
        {...actions}
        onOpenFile={openFile}
        onReveal={reveal}
      />,
    );

    expect(screen.getByText("已完成")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /下载/ })).toBeEnabled();
    await user.click(screen.getByRole("button", { name: "播放 夜航船 的成品" }));
    expect(openFile).toHaveBeenCalledWith(task);
    await user.click(screen.getByRole("button", { name: "在文件夹中定位 夜航船" }));
    expect(reveal).toHaveBeenCalledWith(task);
    await user.click(screen.getByRole("button", { name: "夜航船" }));
    expect(actions.onOpenDetail).toHaveBeenCalledWith(task);
  });

  it("surfaces DRM markers and failure reasons", () => {
    const task = makeTask({
      title: "受保护的课程",
      status: "failed",
      drm: true,
      error: "签名链接已过期，请重新捕获后再试",
      downloadable: false,
    });
    render(<TaskRow task={task} {...handlers()} />);

    expect(screen.getByText("DRM")).toBeInTheDocument();
    expect(screen.getByText("下载失败")).toBeInTheDocument();
    expect(screen.getByText("签名链接已过期，请重新捕获后再试")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /下载/ })).toBeDisabled();
  });
});
