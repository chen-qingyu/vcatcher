import { describe, expect, it } from "vitest";
import {
  formatDateTime,
  formatDomain,
  formatLogTime,
  humanDuration,
  humanElapsed,
  humanSize,
} from "./format";

describe("format helpers", () => {
  it("formats binary file sizes and keeps unknown values explicit", () => {
    expect(humanSize(null)).toBe("—");
    expect(humanSize(0)).toBe("0 B");
    expect(humanSize(1024)).toBe("1.0 KiB");
    expect(humanSize(1536)).toBe("1.5 KiB");
    expect(humanSize(10 * 1024 * 1024)).toBe("10.0 MiB");
    expect(humanSize(1024 ** 4)).toBe("1.0 TiB");
  });

  it("formats durations in compact clock notation", () => {
    expect(humanDuration(null)).toBe("—");
    expect(humanDuration(0)).toBe("—");
    expect(humanDuration(75)).toBe("1:15");
    expect(humanDuration(3661)).toBe("1:01:01");
    expect(humanElapsed(42)).toBe("42 秒");
    expect(humanElapsed(125)).toBe("2 分 5 秒");
    expect(humanElapsed(7300)).toBe("2 小时 1 分");
  });

  it("extracts readable hosts from media and blob URLs", () => {
    expect(formatDomain("https://www.example.com/watch?v=1")).toBe("example.com");
    expect(formatDomain("https://cdn.example.org/a.m3u8")).toBe("cdn.example.org");
    expect(formatDomain("blob:https://site.example/123")).toBe("site.example");
    expect(formatDomain("not a url")).toBe("not a url");
  });

  it("formats local date and log timestamps", () => {
    const stamp = new Date(2026, 0, 2, 3, 4, 5).toISOString();
    expect(formatDateTime(stamp)).toBe("2026-01-02 03:04");
    expect(formatLogTime(stamp)).toBe("2026-01-02 03:04:05");
    expect(formatDateTime("")).toBe("—");
  });
});
