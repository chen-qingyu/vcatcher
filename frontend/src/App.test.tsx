import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import App from "./App";
import { idleCapture, makeTask, makeTasksPayload, sampleConfig } from "./test/fixtures";
import type { CaptureSnapshot } from "./lib/types";

function jsonResponse(data: unknown, status = 200): Response {
  return {
    ok: status >= 200 && status < 300,
    status,
    statusText: status === 200 ? "OK" : "Accepted",
    headers: { get: (name: string) => (name.toLowerCase() === "content-type" ? "application/json" : null) },
    json: async () => data,
  } as Response;
}

describe("App workbench integration", () => {
  let captureState: CaptureSnapshot | null;
  let tasks: ReturnType<typeof makeTask>[];
  let fetchMock: ReturnType<typeof vi.fn>;

  beforeEach(() => {
    window.localStorage.clear();
    document.documentElement.removeAttribute("data-theme");
    document.head.innerHTML = '<meta name="vcatcher-token" content="test-token">';
    window.location.hash = "#/workbench";
    captureState = null;
    tasks = [
      makeTask({
        id: "done000001",
        title: "旧城胶片 · 4K 修复版",
        status: "completed",
        size_bytes: 420 * 1024 * 1024,
        duration: 800,
      }),
      makeTask({
        id: "ready00001",
        title: "海边延时摄影",
        status: "ready",
        created_at: "2026-12-17T02:00:00+00:00",
      }),
    ];
    fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const method = (init?.method ?? "GET").toUpperCase();
      if (url.startsWith("/api/tasks?")) return jsonResponse(makeTasksPayload(tasks));
      if (url === "/api/health") {
        return jsonResponse({
          ok: true,
          version: "1.0.0",
          running: [],
          capturing: Boolean(captureState?.state === "running"),
          home: "C:\\Media\\home",
        });
      }
      if (url === "/api/capture" && method === "POST") {
        const body = JSON.parse(String(init?.body ?? "{}")) as { url: string; open_only: boolean };
        captureState = {
          ...idleCapture,
          state: "running",
          armed: !body.open_only,
          url: body.url,
          started_at: 1_700_000_100,
          finished_at: null,
          elapsed: 0,
          events: [
            {
              kind: "info",
              message: "浏览器已启动，正在监听媒体请求",
              task_id: "",
              at: 1_700_000_101,
              data: {},
            },
          ],
        };
        return jsonResponse({ capture: captureState }, 202);
      }
      if (url.startsWith("/api/capture")) return jsonResponse({ capture: captureState });
      if (url === "/api/config") return jsonResponse(sampleConfig);
      throw new Error(`Unexpected request: ${method} ${url}`);
    });
    vi.stubGlobal("fetch", fetchMock);
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    window.location.hash = "";
    document.head.innerHTML = "";
  });

  it("renders live workbench data from the panel API", async () => {
    render(<App />);

    expect(await screen.findByRole("heading", { name: /把喜欢的网页视频/ })).toBeInTheDocument();
    expect(await screen.findByText("旧城胶片 · 4K 修复版")).toBeInTheDocument();
    expect(screen.getByText("海边延时摄影")).toBeInTheDocument();
    expect(screen.getByText("本机服务运行中")).toBeInTheDocument();
    expect(screen.getByText(/v1\.0\.0/)).toBeInTheDocument();
  });

  it("validates the URL and sends an authenticated capture request", async () => {
    const user = userEvent.setup();
    render(<App />);
    const submit = await screen.findByRole("button", { name: "开始捕获" });

    await user.click(submit);
    expect(await screen.findByRole("alert")).toHaveTextContent("请先填写网页地址");
    expect(fetchMock.mock.calls.some(([, init]) => (init as RequestInit | undefined)?.method === "POST")).toBe(false);

    const input = screen.getByRole("textbox", { name: "网页 URL" });
    await user.type(input, "https://example.com/watch");
    await user.click(submit);

    await waitFor(() => {
      expect(fetchMock.mock.calls.some(([url, init]) => String(url) === "/api/capture" && (init as RequestInit).method === "POST")).toBe(true);
    });
    const call = fetchMock.mock.calls.find(
      ([url, init]) => String(url) === "/api/capture" && (init as RequestInit | undefined)?.method === "POST",
    );
    expect(call).toBeDefined();
    const init = call?.[1] as RequestInit;
    expect((init.headers as Record<string, string>)["X-Vcatcher-Token"]).toBe("test-token");
    const payload = JSON.parse(String(init.body)) as Record<string, unknown>;
    expect(payload).toMatchObject({
      url: "https://example.com/watch",
      open_only: false,
      headless: false,
      use_proxy: true,
      auto_download: true,
    });

    const captureSection = screen.getByRole("region", { name: "新建捕获" });
    expect(await within(captureSection).findByText("正在识别")).toBeInTheDocument();
    expect(within(captureSection).getByText("浏览器已启动，正在监听媒体请求")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "开始捕获" })).toBeDisabled();
    expect(screen.getByRole("button", { name: /^停止$/ })).toBeEnabled();
  });
});
