import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import { api } from "../lib/api";
import { makeTask } from "../test/fixtures";
import { DownloadDialog } from "./DownloadDialog";

describe("DownloadDialog", () => {
  it("submits the per-download overrides and then closes", async () => {
    const user = userEvent.setup();
    const task = makeTask({ title: "夜航船", status: "completed" });
    const download = vi.spyOn(api, "download").mockResolvedValue({ job: null });
    const onClose = vi.fn();
    const onStarted = vi.fn();
    const notify = vi.fn();

    render(
      <DownloadDialog
        task={task}
        defaultOutputDir="C:\\Media\\downloads"
        keepSegmentsDefault
        onClose={onClose}
        onStarted={onStarted}
        notify={notify}
      />,
    );

    expect(screen.getByRole("heading", { name: "下载任务" })).toBeInTheDocument();
    expect(screen.getByText(/Media.*downloads/)).toBeInTheDocument();
    await user.type(screen.getByPlaceholderText("留空使用默认输出目录"), "D:\\Custom");
    await user.click(screen.getByRole("switch", { name: "重新下载" }));
    await user.click(screen.getByRole("button", { name: "开始下载" }));

    await waitFor(() => {
      expect(download).toHaveBeenCalledWith(task.id, {
        force: true,
        keepSegments: true,
        outputDir: "D:\\Custom",
      });
    });
    expect(notify).toHaveBeenCalledWith("已开始下载：夜航船", "success");
    expect(onStarted).toHaveBeenCalledOnce();
    expect(onClose).toHaveBeenCalledOnce();
  });

  it("keeps the dialog open and explains an API failure", async () => {
    const user = userEvent.setup();
    const onClose = vi.fn();
    vi.spyOn(api, "download").mockRejectedValue(new Error("该任务正在下载中"));
    render(
      <DownloadDialog
        task={makeTask()}
        defaultOutputDir="C:\\Media\\downloads"
        keepSegmentsDefault={false}
        onClose={onClose}
        onStarted={vi.fn()}
        notify={vi.fn()}
      />,
    );
    await user.click(screen.getByRole("button", { name: "开始下载" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("该任务正在下载中");
    expect(onClose).not.toHaveBeenCalled();
  });
});
