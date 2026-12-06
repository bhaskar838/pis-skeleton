import type { SourceRunDetail } from "@dcs/api-client";
import { describe, expect, it } from "vitest";

import { isRunFinished, runStatus, runSteps, sourceChannel, sourceStatus, triggerLabel } from "./sources";

function detail(extra: Partial<SourceRunDetail> = {}): SourceRunDetail {
  return {
    id: "r1",
    source_id: "s1",
    status: "succeeded",
    trigger: "upload",
    outcome: "ingested",
    reason: null,
    upload_id: "u1",
    filename: "members.xlsx",
    rows: 120,
    datasets: 2,
    retry_of: null,
    retryable: false,
    created_at: "2026-12-06T10:00:00Z",
    started_at: "2026-12-06T10:00:01Z",
    finished_at: "2026-12-06T10:00:09Z",
    source_name: "File uploads",
    channel: "upload",
    size: 2048,
    sha256: "ab".repeat(32),
    duplicate_of: null,
    attempt: 1,
    scan_verdict: "clean",
    scan_engine: "ClamAV 1.4.1",
    malware: null,
    format: "xlsx",
    mime: "application/zip",
    flags: [],
    parser: "spreadsheet",
    parts: 2,
    detail: null,
    archive: null,
    batch_id: "b1",
    ...extra,
  };
}

const states = (d: SourceRunDetail) => runSteps(d).map((s) => s.state);

describe("labels", () => {
  it("names channels and states, with fallbacks", () => {
    expect(sourceChannel("email").label).toBe("E-mail");
    expect(sourceChannel("carrier-pigeon")).toEqual({ label: "carrier-pigeon", how: "" });
    expect(sourceStatus("paused")).toEqual({ label: "Paused", tone: "warning" });
    expect(sourceStatus("odd").tone).toBe("neutral");
    expect(runStatus({ status: "succeeded", outcome: "duplicate" }).label).toBe("Already received");
    expect(runStatus({ status: "quarantined", outcome: "quarantined" })).toEqual({ label: "Needs attention", tone: "warning" });
    expect(runStatus({ status: "weird" as SourceRunDetail["status"], outcome: null }).label).toBe("weird");
    expect([isRunFinished("queued"), isRunFinished("running"), isRunFinished("failed")]).toEqual([false, false, true]);
  });

  it("tells a retry from a duplicate processed anyway", () => {
    expect(triggerLabel({ trigger: "manual", retry_of: "r0" })).toBe("Run again");
    expect(triggerLabel({ trigger: "manual", retry_of: null })).toBe("Processed anyway");
    expect(triggerLabel({ trigger: "sftp", retry_of: null })).toBe("Sent by SFTP");
    expect(triggerLabel({ trigger: "other", retry_of: null })).toBe("other");
  });
});

describe("runSteps", () => {
  it("a succeeded run has every step done, with its counts", () => {
    const steps = runSteps(detail());
    expect(steps.map((s) => s.state)).toEqual(Array(6).fill("done"));
    expect(steps.find((s) => s.key === "read")?.note).toBe("Spreadsheet · 2 tables · 120 rows");
    expect(steps[0]?.note).toBe("members.xlsx · 2.0 KB");
  });

  it("a duplicate stops after storing", () => {
    const d = detail({ outcome: "duplicate", sha256: null, scan_verdict: null, format: null, parser: null, batch_id: null });
    expect(states(d)).toEqual(["done", "done", "skipped", "skipped", "skipped", "skipped"]);
  });

  it("a virus stops the run at the scan", () => {
    const d = detail({ status: "quarantined", outcome: "quarantined", reason: "MALWARE_DETECTED", scan_verdict: "infected", malware: "Eicar", format: null, parser: null, batch_id: null });
    expect(states(d)).toEqual(["done", "done", "failed", "skipped", "skipped", "skipped"]);
    expect(runSteps(d)[2]?.note).toBe("Virus found · Found: Eicar");
  });

  it("an unreadable format stops at reading", () => {
    const d = detail({ status: "quarantined", outcome: "quarantined", reason: "UNSUPPORTED_FORMAT", parser: null, datasets: null, rows: null, batch_id: null });
    expect(states(d)).toEqual(["done", "done", "done", "done", "failed", "skipped"]);
    expect(runSteps(d)[4]?.note).toBe("Format not supported yet");
  });

  it("a failure on our side stops where the results end", () => {
    const d = detail({ status: "failed", outcome: "failed", reason: "INTERNAL_ERROR", scan_verdict: null, format: null, parser: null, batch_id: null });
    expect(states(d)).toEqual(["done", "done", "failed", "skipped", "skipped", "skipped"]);
  });

  it("a running run is at its first step without a result", () => {
    const d = detail({ status: "running", outcome: null, format: null, parser: null, batch_id: null, finished_at: null });
    expect(states(d)).toEqual(["done", "done", "done", "current", "pending", "pending"]);
  });
});
