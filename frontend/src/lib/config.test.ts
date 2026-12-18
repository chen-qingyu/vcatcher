import { describe, expect, it } from "vitest";
import { sampleConfig } from "../test/fixtures";
import {
  buildDraft,
  configSectionForPath,
  dirtySettingPaths,
  normalizeDraft,
  serializeDraft,
} from "./config";

describe("config draft helpers", () => {
  it("round-trips booleans and scalars into editable strings", () => {
    const draft = buildDraft(sampleConfig.values);
    expect(draft["capture.auto_download"]).toBe(true);
    expect(draft["capture.listen_seconds"]).toBe("3600");
    expect(draft["general.work_dir"]).toBe("");
    expect(dirtySettingPaths(sampleConfig.values, draft)).toEqual([]);
  });

  it("detects and serialises only real changes", () => {
    const draft = buildDraft(sampleConfig.values);
    draft["capture.headless"] = true;
    draft["capture.listen_seconds"] = "120";
    draft["general.work_dir"] = "  D:\\Scratch  ";
    expect(dirtySettingPaths(sampleConfig.values, draft)).toEqual([
      "general.work_dir",
      "capture.headless",
      "capture.listen_seconds",
    ]);
    expect(serializeDraft(draft["capture.headless"], "bool")).toBe("true");
    expect(serializeDraft(draft["capture.listen_seconds"], "float")).toBe("120");
    expect(serializeDraft(draft["general.work_dir"], "str")).toBe("  D:\\Scratch  ");
  });

  it("normalises list whitespace and maps nested proxy settings", () => {
    expect(normalizeDraft(" a, b ,, c ", "list")).toBe("a, b, c");
    expect(configSectionForPath("capture.proxy.enabled")).toBe("capture.proxy");
    expect(configSectionForPath("capture.headless")).toBe("capture");
    expect(configSectionForPath("panel.port")).toBe("panel");
  });
});
