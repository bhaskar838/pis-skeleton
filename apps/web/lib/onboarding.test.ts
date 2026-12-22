import type { DatasetSummary, DrpSnapshot, Recommendation, ReviewList, Source } from "@dcs/api-client";
import { describe, expect, it } from "vitest";

import { finished, needsYou, stages, type StatusInputs } from "./onboarding";

function source(changes: Partial<Source> = {}): Source {
  return {
    id: "src_1",
    name: "Razorpay",
    channel: "api",
    status: "active",
    created_at: "2026-12-01T00:00:00Z",
    files: 0,
    rows: 120,
    runs: 1,
    problems: 0,
    last_run: null,
    last_success_at: "2026-12-16T06:00:00Z",
    ...changes,
  } as Source;
}

function run(status: string) {
  return { status } as Source["last_run"];
}

function dataset(status: DatasetSummary["status"]): DatasetSummary {
  return { status } as DatasetSummary;
}

function reviews(n: number, more = false): ReviewList {
  return {
    items: Array.from({ length: n }, () => ({})),
    next_cursor: more ? "c" : null,
  } as unknown as ReviewList;
}

const DRP = {
  content_hash: "sha256:x",
  generated_at: "2026-12-16T10:00:00Z",
  drp: {
    drp_version: "1.0",
    entities: {},
    domains: { sales: "READY", finance: "PARTIAL", web: "MISSING" },
    business_signals: {},
  },
} as unknown as DrpSnapshot;

function recommendation(statuses: string[]): Recommendation {
  return { items: statuses.map((status) => ({ status })) } as unknown as Recommendation;
}

function inputs(over: Partial<StatusInputs> = {}): StatusInputs {
  return {
    sources: [],
    datasets: [],
    reviews: reviews(0),
    drp: null,
    drpReadable: true,
    recommendation: null,
    recommendationReadable: true,
    ...over,
  };
}

function states(over: Partial<StatusInputs>): string[] {
  return stages(inputs(over)).map((s) => `${s.key}:${s.state}`);
}

describe("O-05's timeline (P4-T9d)", () => {
  it("starts with connecting and waits for everything else", () => {
    const list = stages(inputs());
    expect(list.map((s) => s.label)).toEqual([
      "Connected",
      "Ingesting",
      "Profiling",
      "Mapping",
      "Readiness",
      "Toolkit ready",
    ]);
    expect(list[0]).toMatchObject({
      state: "active",
      detail: "Connect an app or upload files",
      href: "/onboarding/plan",
    });
    expect(list.slice(1).every((s) => s.state === "waiting")).toBe(true);
    expect(needsYou(list)).toBe(0);
    expect(finished(list)).toBe(false);
  });

  it("follows the data: reading, profiling, mapping", () => {
    expect(
      states({ sources: [source({ last_run: run("running"), last_success_at: null, rows: 0 })] }),
    ).toEqual([
      "connected:done",
      "ingesting:active",
      "profiling:waiting",
      "mapping:waiting",
      "readiness:waiting",
      "toolkit:waiting",
    ]);
    const list = stages(
      inputs({
        sources: [source()],
        datasets: [dataset("profiled"), dataset("registered"), dataset("archived")],
      }),
    );
    expect(list[1]).toMatchObject({ state: "done", detail: "120 rows read" });
    expect(list[2]).toMatchObject({ state: "active", detail: "1 of 2 datasets profiled" });
    expect(list[3]).toMatchObject({ state: "active", detail: "Mapping your data to the model" });
  });

  it("says what needs a person, with the count", () => {
    const list = stages(
      inputs({
        sources: [source({ status: "needs_reauth" }), source({ last_run: run("failed") })],
        datasets: [dataset("profiled")],
        reviews: reviews(50, true),
      }),
    );
    expect(list[0]).toMatchObject({
      state: "needs_you",
      detail: "1 source to sign in to again",
      href: "/sources",
    });
    expect(list[1]).toMatchObject({ state: "needs_you", detail: "1 source whose last run failed" });
    expect(list[3]).toMatchObject({ state: "needs_you", detail: "Needs you: 50+", href: "/studio/reviews" });
    expect(needsYou(list)).toBe(3);
  });

  it("ends when the toolkit is assessed", () => {
    const ready = inputs({ sources: [source()], datasets: [dataset("profiled")], drp: DRP });
    expect(states(ready).slice(3)).toEqual(["mapping:done", "readiness:done", "toolkit:active"]);
    expect(stages(ready)[4]).toMatchObject({ detail: "1 of 3 areas ready", href: "/studio/readiness" });
    const done = stages({ ...ready, recommendation: recommendation(["primary", "secondary", "locked"]) });
    expect(done[5]).toMatchObject({
      state: "done",
      detail: "2 tools recommended",
      href: "/toolkit/recommendation",
    });
    expect(finished(done)).toBe(true);
    expect(stages({ ...ready, recommendation: recommendation(["locked"]) })[5]?.detail).toBe(
      "Assessed: no tool fits your data yet",
    );
  });

  it("hides what the person may not read rather than guessing", () => {
    expect(
      states({
        sources: null,
        datasets: null,
        reviews: null,
        drpReadable: false,
        recommendationReadable: false,
      }),
    ).toEqual([
      "connected:hidden",
      "ingesting:hidden",
      "profiling:hidden",
      "mapping:hidden",
      "readiness:hidden",
      "toolkit:hidden",
    ]);
  });
});
