import { describe, expect, it } from "vitest";

import { channelLabel, formatSize, statusTone, utc } from "./runs";

describe("M-03 run helpers", () => {
  it("names channels and keeps unknown ones as their code", () => {
    expect(channelLabel("upload")).toBe("Browser upload");
    expect(channelLabel("sftp")).toBe("SFTP drop");
    expect(channelLabel("api")).toBe("api");
  });

  it("colours statuses, neutral when unknown or missing", () => {
    expect(statusTone("succeeded")).toBe("success");
    expect(statusTone("quarantined")).toBe("warning");
    expect(statusTone("failed")).toBe("danger");
    expect(statusTone("running")).toBe("primary");
    expect(statusTone("something-new")).toBe("neutral");
    expect(statusTone(null)).toBe("neutral");
    expect(statusTone(undefined)).toBe("neutral");
  });

  it("formats sizes in 1,024 steps", () => {
    expect(formatSize(0)).toBe("0 B");
    expect(formatSize(1023)).toBe("1023 B");
    expect(formatSize(1024)).toBe("1.0 KB");
    expect(formatSize(1536)).toBe("1.5 KB");
    expect(formatSize(5 * 1024 ** 3)).toBe("5.0 GB");
    expect(formatSize(2 * 1024 ** 5)).toBe("2048.0 TB"); // stays at the largest unit
    expect(formatSize(null)).toBe("—");
    expect(formatSize(-1)).toBe("—");
    expect(formatSize(Number.NaN)).toBe("—");
  });

  it("shows times in UTC to the second", () => {
    expect(utc("2026-12-07T10:15:30.123456+00:00")).toBe("2026-12-07 10:15:30");
    expect(utc(null)).toBe("—");
  });
});
