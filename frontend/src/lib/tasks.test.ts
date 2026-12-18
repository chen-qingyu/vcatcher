import { describe, expect, it } from "vitest";
import { makeTask } from "../test/fixtures";
import {
  defaultDirection,
  filterTasks,
  groupCounts,
  jobProgress,
  qualifies,
  sortRecent,
  sortTasks,
  statusGroup,
  summarizeCounts,
} from "./tasks";

const job = (overrides: Partial<NonNullable<ReturnType<typeof makeTask>["job"]>> = {}) => ({
  task_id: "a1b2c3d4e5",
  status: "running" as const,
  message: "下载中",
  bytes_done: 0,
  bytes_total: null,
  completed: 0,
  total: 0,
  started_at: 0,
  finished_at: null,
  ...overrides,
});

describe("task domain helpers", () => {
  it("groups statuses, including panel jobs that have not updated the row yet", () => {
    expect(statusGroup(makeTask({ status: "ready" }))).toBe("pending");
    expect(statusGroup(makeTask({ status: "ready", job: job({ status: "queued" }) }))).toBe("active");
    expect(statusGroup(makeTask({ status: "completed" }))).toBe("completed");
    expect(statusGroup(makeTask({ status: "failed" }))).toBe("failed");
    expect(statusGroup(makeTask({ status: "skipped" }))).toBe("skipped");
    expect(groupCounts([
      makeTask({ id: "1", status: "ready" }),
      makeTask({ id: "2", status: "completed" }),
      makeTask({ id: "3", status: "failed" }),
    ])).toEqual({ all: 3, pending: 1, active: 0, completed: 1, failed: 1, skipped: 0 });
  });

  it("summarises server counts", () => {
    expect(summarizeCounts({ discovered: 2, ready: 3, downloading: 1, merging: 2, completed: 7, failed: 1, skipped: 4 })).toEqual({
      all: 20,
      pending: 5,
      active: 3,
      completed: 7,
      failed: 1,
      skipped: 4,
    });
  });

  it("filters by search, status group and kind together", () => {
    const tasks = [
      makeTask({ id: "one", title: "雨夜电台", status: "failed", kind: "hls", page_url: "https://music.example/live" }),
      makeTask({ id: "two", title: "夜航船", status: "completed", kind: "mp4" }),
      makeTask({ id: "three", title: "雨夜预告", status: "ready", kind: "mp4" }),
    ];
    expect(filterTasks(tasks, { query: "雨夜", group: "all", kind: "" }).map((task) => task.id)).toEqual(["one", "three"]);
    expect(filterTasks(tasks, { query: "music.example", group: "all", kind: "" }).map((task) => task.id)).toEqual(["one"]);
    expect(filterTasks(tasks, { query: "", group: "pending", kind: "mp4" }).map((task) => task.id)).toEqual(["three"]);
    expect(filterTasks(tasks, { query: "ONE", group: "failed", kind: "hls" }).map((task) => task.id)).toEqual(["one"]);
  });

  it("sinks missing values to the bottom in both sort directions", () => {
    const tasks = [
      makeTask({ id: "missing", size_bytes: null }),
      makeTask({ id: "small", size_bytes: 10 }),
      makeTask({ id: "big", size_bytes: 100 }),
    ];
    expect(sortTasks(tasks, "size", -1).map((task) => task.id)).toEqual(["big", "small", "missing"]);
    expect(sortTasks(tasks, "size", 1).map((task) => task.id)).toEqual(["small", "big", "missing"]);
    expect(defaultDirection("size")).toBe(-1);
    expect(defaultDirection("title")).toBe(1);
  });

  it("sorts text with numeric awareness", () => {
    const tasks = [
      makeTask({ id: "ten", title: "第 10 集" }),
      makeTask({ id: "two", title: "第 2 集" }),
      makeTask({ id: "one", title: "第 1 集" }),
    ];
    expect(sortTasks(tasks, "title", 1).map((task) => task.id)).toEqual(["one", "two", "ten"]);
  });

  it("applies either auto-download threshold at its boundary", () => {
    const thresholds = { min_seconds: 60, min_size_mb: 3 };
    expect(qualifies(makeTask({ duration: 60, size_bytes: 0 }), thresholds)).toBe(true);
    expect(qualifies(makeTask({ duration: 1, size_bytes: 3 * 1024 * 1024 }), thresholds)).toBe(true);
    expect(qualifies(makeTask({ duration: 59, size_bytes: 3 * 1024 * 1024 - 1 }), thresholds)).toBe(false);
  });

  it("derives progress from segments or bytes and handles queued work", () => {
    const bySegment = makeTask({ status: "downloading", job: job({ completed: 25, total: 100, message: "下载中" }) });
    expect(jobProgress(bySegment)).toMatchObject({ percent: 25 });
    expect(jobProgress(bySegment)?.label).toContain("25/100");

    const byBytes = makeTask({ status: "downloading", size_bytes: 2000, job: job({ bytes_done: 500 }) });
    expect(jobProgress(byBytes)).toMatchObject({ percent: 25 });
    expect(jobProgress(makeTask({ status: "downloading", job: job({ status: "queued" }) }))).toEqual({
      percent: null,
      label: "下载中",
    });
    expect(jobProgress(makeTask({ status: "downloading" }))).toEqual({ percent: null, label: "正在下载" });
    expect(jobProgress(makeTask({ status: "merging" }))).toEqual({ percent: null, label: "正在合并音视频" });
    expect(jobProgress(makeTask({ status: "ready", job: job({ status: "failed", message: "坏了" }) }))).toMatchObject({
      failed: true,
      label: "下载失败",
    });
    expect(jobProgress(makeTask({ status: "ready" }))).toBeNull();
  });

  it("pins running tasks and otherwise keeps recent tasks newest first", () => {
    const tasks = [
      makeTask({ id: "old-failed", status: "failed", created_at: "2026-12-17T00:00:00+00:00" }),
      makeTask({ id: "new-done", status: "completed", created_at: "2026-12-18T02:00:00+00:00" }),
      makeTask({ id: "running", status: "downloading", created_at: "2026-12-16T00:00:00+00:00" }),
      makeTask({ id: "mid", status: "ready", created_at: "2026-12-18T01:00:00+00:00" }),
    ];
    expect(sortRecent(tasks).map((task) => task.id)).toEqual(["running", "new-done", "mid", "old-failed"]);
  });
});
