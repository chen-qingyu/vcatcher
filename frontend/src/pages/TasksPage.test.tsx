import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import type { TaskActionHandlers } from "../components/TaskRow";
import { makeTask, makeTasksPayload } from "../test/fixtures";
import { TasksPage } from "./TasksPage";

function actions(): TaskActionHandlers {
  return {
    onOpenDetail: vi.fn(),
    onDownload: vi.fn(),
    onOpenFile: vi.fn(),
    onReveal: vi.fn(),
    onDelete: vi.fn(),
  };
}

const tasks = [
  makeTask({ id: "pending001", title: "待处理的视频", status: "ready", duration: 300 }),
  makeTask({ id: "done000001", title: "已完成的视频", status: "completed", duration: 420 }),
  makeTask({ id: "failed0001", title: "失败的视频", status: "failed", duration: 360 }),
  makeTask({ id: "smallready", title: "较小的预告", status: "ready", duration: 15, size_bytes: 2 * 1024 * 1024 }),
];

function renderPage(params = new URLSearchParams()) {
  const onBulkDelete = vi.fn();
  const onRefreshTasks = vi.fn();
  const result = render(
    <TasksPage
      tasksData={makeTasksPayload(tasks)}
      tasksError={null}
      initialParams={params}
      onRefreshTasks={onRefreshTasks}
      onBulkDelete={onBulkDelete}
      notify={vi.fn()}
      {...actions()}
    />,
  );
  return { ...result, onBulkDelete, onRefreshTasks };
}

describe("TasksPage", () => {
  it("filters by status and lets the user clear an empty search", async () => {
    const user = userEvent.setup();
    renderPage();

    expect(screen.getByText("待处理的视频")).toBeInTheDocument();
    expect(screen.getByText("已完成的视频")).toBeInTheDocument();
    const tabs = screen.getByRole("group", { name: "按状态筛选" });
    await user.click(within(tabs).getByRole("button", { name: /已完成/ }));
    expect(screen.getByText("已完成的视频")).toBeInTheDocument();
    expect(screen.queryByText("待处理的视频")).not.toBeInTheDocument();
    expect(screen.queryByText("失败的视频")).not.toBeInTheDocument();

    const search = screen.getByRole("searchbox", { name: "搜索任务" });
    await user.type(search, "不存在的关键词");
    expect(screen.getByText("没有符合条件的任务")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: /清除全部筛选/ }));
    expect(screen.getByText("待处理的视频")).toBeInTheDocument();
  });

  it("focuses search with / and restores the list with Escape", async () => {
    const user = userEvent.setup();
    renderPage();
    await user.keyboard("/");
    const search = screen.getByRole("searchbox", { name: "搜索任务" });
    expect(search).toHaveFocus();
    await user.type(search, "夜航船");
    expect(screen.getByText("没有符合条件的任务")).toBeInTheDocument();
    await user.keyboard("{Escape}");
    expect(search).toHaveValue("");
    expect(screen.getByText("待处理的视频")).toBeInTheDocument();
  });

  it("selects a large task and requests a bulk delete with only its id", async () => {
    const user = userEvent.setup();
    const { onBulkDelete } = renderPage();
    await user.click(screen.getByRole("checkbox", { name: "选择任务 待处理的视频" }));
    const bar = screen.getByRole("region", { name: "批量操作" });
    expect(bar.querySelector(".selection-count")).toHaveTextContent("1");
    await user.click(within(bar).getByRole("button", { name: /删除记录/ }));
    expect(onBulkDelete).toHaveBeenCalledWith(["pending001"]);
    await user.click(within(bar).getByRole("button", { name: "取消选择" }));
    expect(screen.queryByRole("region", { name: "批量操作" })).not.toBeInTheDocument();
  });

  it("honours status deep links from overview cards", () => {
    const params = new URLSearchParams("status=failed");
    renderPage(params);
    expect(screen.getByText("失败的视频")).toBeInTheDocument();
    expect(screen.queryByText("待处理的视频")).not.toBeInTheDocument();
    const tabs = screen.getByRole("group", { name: "按状态筛选" });
    expect(within(tabs).getByRole("button", { name: /失败/ })).toHaveAttribute("aria-pressed", "true");
  });
});
