import { describe, expect, it } from "vitest";

import {
  caseLabel,
  DIGEST,
  formatBytes,
  imageFacts,
  nextStep,
  outcomeLabel,
  reportOf,
  reportState,
  REPOSITORY,
  type Setting,
  statusLabel,
  statusTone,
  thresholds,
  TOOL_ID,
  toolHref,
  VERSION,
  versionActions,
  versionHref,
} from "./tools";

const PASSED = {
  suite_version: "1.0",
  eri_version: "1.0",
  tool: { id: "ref.echo", version: "0.1.0" },
  passed: true,
  cases: [
    { case: "manifest", passed: true, outcome: "checked", errors: [], notes: [], seconds: null },
    { case: "empty", passed: true, outcome: "succeeded", errors: [], notes: [], seconds: 1.25 },
  ],
};
const FAILED = { ...PASSED, passed: false, cases: [{ ...PASSED.cases[1], passed: false, outcome: "failed", errors: ["exit 1"], notes: ["ValueError at x.py:3"] }] };

describe("M-09 tool registry (ADR-0085, ADR-0111, ADR-0112)", () => {
  it("checks IDs, versions, digests and repositories as the API does", () => {
    expect(TOOL_ID.test("ref.revenue_by_month")).toBe(true);
    expect(TOOL_ID.test("Ref.echo")).toBe(false);
    expect(VERSION.test("1.2.0-rc.1")).toBe(true);
    expect(VERSION.test("1.2")).toBe(false);
    expect(DIGEST.test(`sha256:${"a".repeat(64)}`)).toBe(true);
    expect(DIGEST.test("latest")).toBe(false); // a tag is never a digest
    expect(REPOSITORY.test("tools/ref.echo")).toBe(true);
    expect(REPOSITORY.test("Tools/ref.echo")).toBe(false);
    expect(REPOSITORY.test("a/b/c/d/e/f")).toBe(false); // five path components at most
  });

  it("labels statuses and their tones", () => {
    expect([statusLabel("published"), statusTone("published")]).toEqual(["Published", "success"]);
    expect([statusLabel("rejected"), statusTone("rejected")]).toEqual(["Rejected", "danger"]);
    expect([statusLabel("odd"), statusTone("odd")]).toEqual(["odd", "neutral"]);
  });

  it("reads a report defensively and says whether it passed", () => {
    expect(reportOf(null)).toBeNull();
    expect(reportOf({ passed: "yes", cases: [] })).toBeNull();
    const report = reportOf(PASSED);
    expect(report?.cases.map((c) => [c.case, c.outcome, c.seconds])).toEqual([
      ["manifest", "checked", null],
      ["empty", "succeeded", 1.25],
    ]);
    expect(reportOf({ passed: false, cases: [{ case: "params", errors: ["x", 3], notes: "no" }] })?.cases[0]).toEqual({
      case: "params",
      passed: false,
      outcome: "",
      errors: ["x"],
      notes: [],
      seconds: null,
    });
    expect([reportState(undefined), reportState(PASSED), reportState(FAILED)]).toEqual(["none", "passed", "failed"]);
    expect([caseLabel("tenant_a"), caseLabel("other")]).toEqual(["Northwind Fitness (tenant_a)", "other"]);
    expect([outcomeLabel("timed_out"), outcomeLabel("new")]).toEqual(["Stopped at its timeout", "new"]);
  });

  it("offers publishing only for an imported version that passed, and nothing without the permission", () => {
    expect(versionActions({ status: "imported", contract_test: PASSED }, "active", true)).toEqual(["publish", "test", "retire"]);
    expect(versionActions({ status: "imported", contract_test: null }, "active", true)).toEqual(["test", "retire"]);
    expect(versionActions({ status: "published", contract_test: PASSED }, "active", true)).toEqual(["test", "retire"]);
    expect(versionActions({ status: "rejected", contract_test: FAILED }, "active", true)).toEqual([]);
    expect(versionActions({ status: "retired", contract_test: PASSED }, "active", true)).toEqual([]);
    expect(versionActions({ status: "imported", contract_test: PASSED }, "active", false)).toEqual([]);
    expect(versionActions({ status: "imported", contract_test: PASSED }, "retired", true)).toEqual([]);
  });

  it("says what an imported version waits for", () => {
    expect(nextStep({ status: "imported", contract_test: null })).toMatch(/has not reported yet/);
    expect(nextStep({ status: "imported", contract_test: PASSED })).toMatch(/publish it/);
    expect(nextStep({ status: "imported", contract_test: FAILED })).toMatch(/failed/);
    expect(nextStep({ status: "published", contract_test: PASSED })).toBeNull();
  });

  it("shows an image's facts, never an environment value", () => {
    const facts = Object.fromEntries(
      imageFacts({
        platform: "linux/amd64",
        user: "10001:10001",
        entrypoint: ["python", "-m", "dcs_tool_sdk"],
        cmd: [],
        env_names: ["DCS_TOOL_MODULE"],
        layers: [{}, {}],
        size: 5 * 1024 * 1024,
        signed_by: "sha256:abc",
      }),
    );
    expect(facts).toEqual({
      Platform: "linux/amd64",
      User: "10001:10001",
      Entrypoint: "python -m dcs_tool_sdk",
      Command: "none",
      "Environment variables": "DCS_TOOL_MODULE",
      Layers: "2",
      Size: "5.0 MiB",
      "Signed by": "sha256:abc",
    });
    expect(imageFacts({})).toContainEqual(["Size", "unknown"]);
    expect([formatBytes(512), formatBytes(2048), formatBytes(3 * 1024 ** 3)]).toEqual(["512 B", "2.0 KiB", "3.0 GiB"]);
  });

  it("finds the Engine bay's thresholds in the panel", () => {
    const setting = (key: string, value: number) => ({ key, value, label: key }) as unknown as Setting;
    const sections = [
      { settings: [setting("engine_bay.primary_percent", 70), setting("engine_bay.max_retries", 2)] },
      { settings: [setting("engine_bay.relevant_percent", 35)] },
    ];
    expect(thresholds(sections).map((s) => [s.key, s.value])).toEqual([
      ["engine_bay.relevant_percent", 35],
      ["engine_bay.primary_percent", 70],
    ]);
    expect(thresholds([])).toEqual([]);
  });

  it("links to a tool and a version", () => {
    expect(toolHref("ref.echo")).toBe("/tools/ref.echo");
    expect(versionHref("ref.echo", "1.0.0-rc.1")).toBe("/tools/ref.echo/1.0.0-rc.1");
  });
});
