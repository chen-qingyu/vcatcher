import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import { api } from "../lib/api";
import { makeDetail, makeTask } from "../test/fixtures";
import { TaskDetailDrawer } from "./TaskDetailDrawer";

describe("TaskDetailDrawer", () => {
  it("loads the task, exposes overview data and switches to logs", async () => {
    const user = userEvent.setup();
    const detail = makeDetail({
      title: "雨夜电台",
      status: "failed",
      error: "HTTP 403：链接已过期",
      page_url: "https://music.example.net/live/rainy-night",
      extra: { codecs: "avc1.640028,mp4a.40.2", alt_renditions: 2 },
    });
    const load = vi.spyOn(api, "taskDetail").mockResolvedValue({
      task: detail,
      job: null,
      logs: [
        { ts: "2026-12-18T02:00:00+00:00", level: "INFO", message: "已识别 HLS 媒体" },
        { ts: "2026-12-18T02:00:05+00:00", level: "ERROR", message: "分片 12 返回 403" },
      ],
    });

    render(
      <TaskDetailDrawer
        taskId={detail.id}
        onClose={vi.fn()}
        onDownload={vi.fn()}
        onOpenFile={vi.fn()}
        onReveal={vi.fn()}
        onDelete={vi.fn()}
      />,
    );

    expect(await screen.findByRole("heading", { name: "雨夜电台" })).toBeInTheDocument();
    expect(load).toHaveBeenCalledWith(detail.id);
    expect(screen.getByText("HTTP 403：链接已过期")).toBeInTheDocument();
    expect(screen.getByText("https://music.example.net/live/rainy-night")).toBeInTheDocument();
    expect(screen.getByText("技术信息")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "下载" })).toBeEnabled();
    expect(screen.getByRole("button", { name: "打开成品" })).toBeDisabled();

    await user.click(screen.getByRole("tab", { name: /运行日志/ }));
    expect(screen.getByText("已识别 HLS 媒体")).toBeInTheDocument();
    expect(screen.getByText("分片 12 返回 403")).toBeInTheDocument();
    expect(screen.getByRole("tab", { name: /运行日志/ })).toHaveAttribute("aria-selected", "true");
  });

  it("uses the overview action callbacks", async () => {
    const user = userEvent.setup();
    const task = makeTask({ title: "夜航船", status: "completed", output_path: "C:\\Media\\夜航船.mp4" });
    vi.spyOn(api, "taskDetail").mockResolvedValue({ task: makeDetail(task), logs: [], job: null });
    const onDownload = vi.fn();
    const onOpenFile = vi.fn();
    const onReveal = vi.fn();
    const onDelete = vi.fn();
    render(
      <TaskDetailDrawer
        taskId={task.id}
        onClose={vi.fn()}
        onDownload={onDownload}
        onOpenFile={onOpenFile}
        onReveal={onReveal}
        onDelete={onDelete}
      />,
    );
    await screen.findByRole("heading", { name: "夜航船" });
    await user.click(screen.getByRole("button", { name: "下载选项" }));
    expect(onDownload).toHaveBeenCalledWith(expect.objectContaining({ id: task.id }));
    await user.click(screen.getByRole("button", { name: "打开成品" }));
    expect(onOpenFile).toHaveBeenCalledOnce();
    await user.click(screen.getByRole("button", { name: "定位" }));
    expect(onReveal).toHaveBeenCalledOnce();
    await user.click(screen.getByRole("button", { name: "删除任务记录" }));
    expect(onDelete).toHaveBeenCalledOnce();
  });
});
