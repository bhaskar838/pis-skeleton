import type {
  BridgeAgent,
  DrpSnapshot,
  ProposalItem,
  Recommendation,
  ReviewList,
  Source,
  ToolActivationList,
} from "@dcs/api-client";
import { describe, expect, it } from "vitest";

import {
  attentionTasks,
  failing,
  freshnessTile,
  newestData,
  qualityScore,
  qualityTile,
  readinessTile,
  signInDue,
  sourcesTile,
  toolkitSummary,
} from "./home";

const NOW = new Date("2026-12-16T12:00:00Z");
// The DRP contract's eleven domains (contracts/drp.v1.json), every one listed in a profile.
const DOMAINS = ["party", "sales", "commerce", "finance", "marketing", "web", "support", "people", "operations", "communication", "generic"];

function source(changes: Partial<Source> = {}): Source {
  return {
    id: "src_1",
    name: "Tally export",
    channel: "upload",
    status: "active",
    created_at: "2026-12-01T00:00:00Z",
    files: 3,
    rows: 120,
    runs: 3,
    problems: 0,
    last_run: null,
    last_success_at: "2026-12-16T06:00:00Z",
    ...changes,
  } as Source;
}

function run(status: string) {
  return { status } as Source["last_run"];
}

function entity(rows: number, dq: number | null, freshness: number | null) {
  return { present: true, rows, history: null, completeness: {}, dq_score: dq, freshness_hours: freshness, sources: [] };
}

function snapshot(entities: Record<string, unknown>, domains: Record<string, string> = {}): DrpSnapshot {
  return {
    content_hash: "sha256:x",
    generated_at: "2026-12-16T10:00:00Z",
    drp: { drp_version: "1.0", entities, domains, business_signals: {} },
  } as unknown as DrpSnapshot;
}

describe("H-01's pipeline health strip (P3-T9d)", () => {
  it("counts sources and says which need attention", () => {
    expect(sourcesTile([])).toMatchObject({ value: "None yet", tone: "neutral", href: "/sources/upload" });
    expect(sourcesTile([source()])).toMatchObject({ value: "1 source", detail: "All received well", tone: "success" });
    expect(sourcesTile([source(), source({ status: "paused" })])).toMatchObject({
      value: "2 sources",
      detail: "1 paused",
      tone: "warning",
    });
    const broken = [source({ last_run: run("failed") }), source({ status: "error" }), source({ last_run: run("succeeded") })];
    expect(sourcesTile(broken)).toMatchObject({ value: "3 sources", detail: "2 need attention", tone: "danger" });
    expect(failing(source({ last_run: run("quarantined") }))).toBe(true);
    expect(failing(source({ last_run: run("running") }))).toBe(false);
  });

  it("puts a source waiting for a new sign-in first (P4-T5c)", () => {
    const sources = [source({ status: "needs_reauth" }), source({ status: "error" }), source({ status: "paused" })];
    expect(sourcesTile(sources)).toMatchObject({ value: "3 sources", detail: "1 needs a new sign-in", tone: "danger" });
    expect(sourcesTile([...sources, source({ status: "needs_reauth" })]).detail).toBe("2 need a new sign-in");
    expect(signInDue(source({ status: "needs_reauth" }))).toBe(true);
    expect(signInDue(source({ status: "error" }))).toBe(false);
  });

  it("says when a computer DCS reads has been away for longer than a night (P5-T9)", () => {
    const computer = (changes: Partial<BridgeAgent> = {}) =>
      ({ hostname: "ACCOUNTS-PC", online: false, overdue: true, last_seen_at: "2026-12-13T12:00:00Z", ...changes }) as BridgeAgent;
    const asleep = computer({ overdue: false });
    expect(sourcesTile([source()], [asleep])).toMatchObject({ detail: "All received well", tone: "success" });
    expect(sourcesTile([source({ status: "paused" })], [computer(), asleep])).toMatchObject({
      value: "1 source",
      detail: "1 computer offline",
      tone: "warning",
      href: "/sources/bridge",
    });
    expect(sourcesTile([source({ status: "error" })], [computer()]).detail).toBe("1 needs attention"); // what failed first
    const nobody = { basic: false, elevated: false };
    expect(
      attentionTasks({ reviews: null, sources: null, computers: [asleep, computer()], now: NOW, proposals: null, deciding: nobody }),
    ).toEqual([
      {
        text: "ACCOUNTS-PC: DCS last heard from this computer 3 days ago. Check that it is on and online",
        href: "/sources/bridge",
      },
    ]);
  });

  it("dates the newest data from the profile, else from the files received", () => {
    const drp = snapshot({ party: entity(10, null, 4), sales_order: entity(5, null, 30), item: { present: false } });
    expect(newestData(drp, null, NOW)).toEqual({ hours: 6, at: "2026-12-16T06:00:00.000Z" }); // 4 h before the profile
    expect(newestData(snapshot({ party: entity(10, null, null) }), [source()], NOW)).toEqual({
      hours: 6,
      at: "2026-12-16T06:00:00Z",
    });
    expect(newestData(null, [source({ last_success_at: null })], NOW)).toBeNull();
    expect(freshnessTile(drp, null, NOW)).toMatchObject({ value: "Newest data 6 hours ago", href: "/studio/readiness" });
    expect(freshnessTile(null, [source()], NOW)).toMatchObject({ detail: "From the files received", href: "/sources" });
    expect(freshnessTile(null, null, NOW)).toMatchObject({ value: "No data yet", tone: "neutral" });
  });

  it("counts the areas ready", () => {
    expect(readinessTile(null)).toMatchObject({ value: "Not profiled yet" });
    const missing = Object.fromEntries(DOMAINS.map((d) => [d, "MISSING"]));
    const drp = snapshot({}, { ...missing, party: "READY", sales: "READY", finance: "PARTIAL" });
    expect(readinessTile(drp)).toMatchObject({ value: "2 of 11 areas ready", detail: "1 partly ready", tone: "success" });
    expect(readinessTile(snapshot({}, missing))).toMatchObject({ value: "0 of 11 areas ready", detail: "Nothing ready yet" });
  });

  it("weights the quality score by rows, and says when nothing is scored", () => {
    expect(qualityScore(null)).toBeNull();
    expect(qualityScore(snapshot({ party: entity(10, null, 1) }))).toBeNull();
    expect(qualityScore(snapshot({ party: entity(30, 0.9, 1), item: entity(10, 0.5, 1), x: entity(5, null, 1) }))).toBeCloseTo(0.8);
    expect(qualityTile(snapshot({ party: entity(10, null, 1) }))).toMatchObject({ value: "Not scored yet" });
    expect(qualityTile(snapshot({ party: entity(30, 0.9, 1), item: entity(10, 0.5, 1) }))).toMatchObject({ value: "80%" });
  });
});

describe("H-01's attention and toolkit (P3-T9d)", () => {
  it("lists reviews, failing sources and the proposals this person may decide", () => {
    const reviews = { items: [{}, {}], next_cursor: null } as unknown as ReviewList;
    const proposals = [{ governance_level: 1 }, { governance_level: 3 }] as ProposalItem[];
    const tasks = attentionTasks({
      reviews,
      sources: [source({ id: "src_9", name: "Shop", last_run: run("failed") }), source()],
      proposals,
      deciding: { basic: true, elevated: false },
    });
    expect(tasks).toEqual([
      { text: "2 mapping reviews wait for a person", href: "/studio/reviews" },
      { text: "Shop: its last file needs attention", href: "/sources/src_9" },
      { text: "1 action proposal waits for your decision", href: "/insights" },
    ]);
    // A database's sign-in is its user's password, and what fails there is a sync.
    const synced = [
      source({ id: "src_8", name: "Shop DB", channel: "database", status: "needs_reauth" }),
      source({ id: "src_6", name: "Till DB", channel: "database", last_run: run("failed") }),
    ];
    expect(attentionTasks({ reviews: null, sources: synced, proposals: null, deciding: { basic: false, elevated: false } }).map((t) => t.text)).toEqual([
      "Shop DB: save its user's new password to keep it syncing",
      "Till DB: its last sync needs attention",
    ]);
    // A warehouse's is its vendor's page or DCS's own key; one stopped by its SSH server's host key says so.
    const held = (extra: object) => ({ connector: "x", settings: {}, tables: [], credential: true, credential_updated_at: null, ...extra }) as unknown as Source["database"];
    const reached = [
      source({ id: "a", name: "Ads", channel: "database", status: "needs_reauth", database: held({ auth_type: "oauth2" }) }),
      source({ id: "b", name: "Lake", channel: "database", status: "needs_reauth", database: held({ auth_type: "generated_key_pair" }) }),
      source({ id: "c", name: "Books", channel: "database", status: "error", database: held({ auth_type: "basic", ssh: { host: "b" } }) }),
    ];
    expect(attentionTasks({ reviews: null, sources: reached, proposals: null, deciding: { basic: false, elevated: false } })).toEqual([
      { text: "Ads: sign in to it again to keep it syncing", href: "/sources/a" },
      { text: "Lake: give it DCS's key again to keep it syncing", href: "/sources/b" },
      { text: "Books: its SSH server showed another host key. Check that it is yours", href: "/sources/c?tab=settings" },
    ]);
    // A source to sign in to again comes before failing ones, and is not listed twice when its sync failed too.
    const signIn = source({ id: "src_7", name: "CRM", status: "needs_reauth", last_run: run("failed") });
    expect(attentionTasks({ reviews: null, sources: [signIn, source({ id: "src_9", name: "Shop", last_run: run("failed") })], proposals: null, deciding: { basic: false, elevated: false } })).toEqual([
      { text: "CRM: sign in to its app again to keep it syncing", href: "/sources/src_7" },
      { text: "Shop: its last file needs attention", href: "/sources/src_9" },
    ]);
    const more = { items: [{}], next_cursor: "c" } as unknown as ReviewList;
    expect(attentionTasks({ reviews: more, sources: null, proposals: null, deciding: { basic: false, elevated: false } })).toEqual([
      { text: "1+ mapping reviews wait for a person", href: "/studio/reviews" },
    ]);
    expect(attentionTasks({ reviews: null, sources: null, proposals, deciding: { basic: false, elevated: true } })[0]?.text).toBe(
      "2 action proposals wait for your decision",
    );
  });

  it("sums up the toolkit", () => {
    const activations = {
      items: [
        { tool_id: "ref.a", status: "active" },
        { tool_id: "ref.b", status: "paused" },
      ],
      sandbox_minutes_month: 12.4,
      sandbox_minutes_quota: 600,
    } as unknown as ToolActivationList;
    const recommendation = {
      items: [
        { tool_id: "ref.a", status: "primary" },
        { tool_id: "ref.c", status: "secondary" },
        { tool_id: "ref.d", status: "locked" },
      ],
    } as unknown as Recommendation;
    expect(toolkitSummary(activations, recommendation)).toEqual({
      active: 1,
      paused: 1,
      waiting: 1,
      lines: ["1 tool running, 1 paused", "1 recommended tool not in your toolkit yet", "12 of 600 sandbox minutes used this month"],
    });
    expect(toolkitSummary(null, null)).toEqual({ active: 0, paused: 0, waiting: 0, lines: [] });
  });
});
