import type { SourceRunDetail, SourceRunStream } from "@dcs/api-client";
import { describe, expect, it } from "vitest";

import {
  chosenTables,
  freshnessView,
  intervalChoices,
  intervalText,
  isRunFinished,
  isSynced,
  leftInFolder,
  LISTED_CHANNELS,
  logText,
  partWords,
  readsFile,
  runReason,
  runStatus,
  runSteps,
  scheduleText,
  sourceChannel,
  sourceStatus,
  sourceSummary,
  spanText,
  streamStatus,
  syncSteps,
  syncTotals,
  triggerLabel,
  listText,
} from "./sources";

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
    files: null,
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
    expect(triggerLabel({ trigger: "webhook", retry_of: null }, "api")).toBe("Webhook");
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

// ---------------------------------------------------------------- API sources (P4-T9a)

function stream(name: string, extra: Partial<SourceRunStream> = {}): SourceRunStream {
  return { name, status: "read", pages: 2, records: 150, tables: 1, reason: null, logs: {}, ...extra };
}

function sync(extra: Partial<SourceRunDetail> = {}): SourceRunDetail {
  return detail({
    channel: "api",
    trigger: "manual",
    outcome: null,
    upload_id: null,
    filename: null,
    size: null,
    sha256: null,
    scan_verdict: null,
    scan_engine: null,
    format: null,
    mime: null,
    parser: null,
    parts: null,
    rows: 300,
    datasets: 2,
    streams: [stream("orders"), stream("payments")],
    ...extra,
  });
}

const syncStates = (d: SourceRunDetail) => syncSteps(d).map((s) => s.state);

describe("API sources", () => {
  it("says what an app connection is and when its data is new", () => {
    expect(sourceStatus("needs_reauth")).toEqual({ label: "Sign in again", tone: "danger" });
    expect(sourceSummary({ channel: "api", files: 0, api: { connector: "razorpay", auth_type: "api_key_pair", settings: {}, streams: [], credential: true, credential_updated_at: null } })).toBe(
      "App connection · Razorpay",
    );
    expect(sourceSummary({ channel: "api", files: 0, api: null })).toBe("App connection");
    expect(sourceSummary({ channel: "upload", files: 1 })).toBe("Browser upload · 1 file");
    expect(sourceSummary({ channel: "sftp", files: 1200 })).toBe("SFTP · 1,200 files");
    expect(freshnessView({ channel: "email" })).toEqual({ label: "When files arrive", tone: "neutral" });
    expect(freshnessView({ channel: "api" })).toEqual({ label: "When synced", tone: "neutral" }); // an older API
    expect(triggerLabel({ trigger: "manual", retry_of: null }, "api")).toBe("Synced now");
    expect(triggerLabel({ trigger: "schedule", retry_of: null }, "api")).toBe("Scheduled");
  });

  it("words a run's reason by its channel", () => {
    expect(runReason("unauthorized", "api")?.title).toBe("Sign-in refused");
    expect(runReason("something_new", "api")?.help).toMatch(/something_new/);
    expect(runReason(null, "api")).toBeUndefined();
    expect(runReason("unauthorized", "upload")?.title).toBe("Stopped"); // a file's reasons are the parser's
  });

  it("labels streams and counts their log lines", () => {
    expect(streamStatus("empty")).toEqual({ label: "Nothing new", tone: "neutral" });
    expect(streamStatus("odd").tone).toBe("neutral");
    expect(logText({ info: 4, warning: 2, error: 1 })).toBe("1 error · 2 warnings");
    expect(logText({ info: 9 })).toBe("");
    expect(syncTotals([stream("a"), stream("b", { status: "failed", records: 0 }), stream("c", { status: "empty", records: 0 })])).toEqual({
      streams: 3,
      read: 2,
      failed: 1,
      records: 150,
    });
  });

  it("walks a finished sync's steps", () => {
    const done = syncSteps(sync());
    expect(done.map((s) => s.state)).toEqual(["done", "done", "done", "done"]);
    expect(done[2]?.note).toBe("2 streams of 2 · 300 records");
    expect(done[3]?.note).toBe("2 tables · ready in Data Studio");
    // nothing new: every stream empty, no batch
    const quiet = sync({ batch_id: null, datasets: null, streams: [stream("orders", { status: "empty", records: 0 })] });
    expect(syncStates(quiet)).toEqual(["done", "done", "done", "skipped"]);
    expect(syncSteps(quiet)[3]?.note).toBe("Nothing new to record");
    // partial: one stream failed, the rest recorded
    expect(syncStates(sync({ status: "partial", streams: [stream("orders"), stream("payments", { status: "failed", reason: "rate_limited" })] }))).toEqual([
      "done",
      "done",
      "done",
      "done",
    ]);
  });

  it("stops at signing in when the check failed, and follows a sync under way", () => {
    const refused = sync({ status: "failed", reason: "unauthorized", batch_id: null, datasets: null, rows: null, streams: [] });
    expect(syncStates(refused)).toEqual(["done", "failed", "skipped", "skipped"]);
    expect(syncSteps(refused)[1]?.note).toBe("Sign-in refused");
    const cancelled = sync({ status: "cancelled", reason: "source_paused", batch_id: null, streams: [] });
    expect(syncStates(cancelled)).toEqual(["done", "skipped", "skipped", "skipped"]);
    const queued = sync({ status: "queued", started_at: null, finished_at: null, batch_id: null, streams: [] });
    expect(syncStates(queued)).toEqual(["done", "current", "pending", "pending"]);
    const failedEverywhere = sync({ status: "failed", batch_id: null, streams: [stream("orders", { status: "failed", records: 0 })] });
    expect(syncStates(failedEverywhere)).toEqual(["done", "done", "failed", "skipped"]);
  });
});

describe("database sources (P5-T8a)", () => {
  const database = { connector: "postgres", auth_type: "basic", settings: {}, tls: { mode: "public" as const, check_name: true, certificates: [] }, tables: [], credential: true, credential_updated_at: null };

  it("are synced like an app's, and named by their engine", () => {
    expect([isSynced("database"), isSynced("api"), isSynced("upload")]).toEqual([true, true, false]);
    expect(LISTED_CHANNELS).toContain("database");
    expect(sourceSummary({ channel: "database", files: 0, database })).toBe("Database · PostgreSQL");
    expect(freshnessView({ channel: "database" })).toEqual({ label: "When synced", tone: "neutral" });
    expect(triggerLabel({ trigger: "manual", retry_of: null }, "database")).toBe("Synced now");
  });

  it("say why they stopped in a database's words", () => {
    expect(runReason("unauthorized", "database")?.title).toBe("The database refused the sign-in");
    expect(runReason("key_not_unique", "database")?.help).toMatch(/Tables tab/);
    expect(runReason("unauthorized", "database", "snowflake")?.title).toBe("The warehouse refused the sign-in");
    expect(runReason("unauthorized", "database", "postgres")?.title).toBe("The database refused the sign-in");
  });

  it("walk a sync's steps by table and row", () => {
    const done = syncSteps(sync({ channel: "database", datasets: 1 }));
    expect(done.map((s) => s.label)).toEqual(["Sync asked for", "Signed in to the database", "Data read and stored", "Datasets recorded"]);
    expect(done[2]?.note).toBe("2 tables of 2 · 300 rows");
    expect(done[3]?.note).toBe("1 dataset · ready in Data Studio");
    const refused = sync({ channel: "database", status: "failed", reason: "tls_failed", batch_id: null, datasets: null, streams: [] });
    expect(syncSteps(refused)[1]).toMatchObject({ state: "failed", note: "The connection could not be secured" });
  });
});

describe("paired computers (P5-T8b)", () => {
  const place = { adapter: "tally", agent_id: "a1", resource_id: "r1", company: { guid: "g", name: "Acme" }, from_day: null };
  const machine = { hostname: "ACCOUNTS-PC", label: "Tally", online: true, paused: false, state: "ready" as const };
  const sync = (extra: Partial<SourceRunDetail>) =>
    detail({
      channel: "bridge",
      trigger: "schedule",
      upload_id: null,
      filename: null,
      batch_id: null,
      rows: null,
      datasets: null,
      size: null,
      ...extra,
    });
  const read: SourceRunStream = { name: "tally", status: "read", pages: 14, records: 1, tables: 0, reason: null, logs: {} };

  it("are listed and synced, and named by their software and computer", () => {
    expect(LISTED_CHANNELS).toContain("bridge");
    expect(isSynced("bridge")).toBe(true);
    const source = { channel: "bridge", files: 3, api: null, database: null };
    expect(sourceSummary({ ...source, bridge: { ...place, machine } })).toBe("DCS Bridge · Tally on ACCOUNTS-PC");
    expect(sourceSummary({ ...source, bridge: { ...place, machine: null } })).toBe("DCS Bridge · Tally, computer no longer paired");
  });

  it("tell a sync from the files it handed over", () => {
    expect(triggerLabel({ trigger: "manual", retry_of: null, upload_id: null }, "bridge")).toBe("Synced now");
    expect(triggerLabel({ trigger: "bridge", retry_of: null, upload_id: "u1" }, "bridge")).toBe("Read on your computer");
    expect(triggerLabel({ trigger: "drive", retry_of: null, upload_id: "u1" }, "api")).toBe("Fetched from the drive");
    expect(triggerLabel({ trigger: "manual", retry_of: "r0", upload_id: "u1" }, "bridge")).toBe("Run again");
    expect(readsFile({ upload_id: "u1" }, "bridge")).toBe(true);
    expect(readsFile({ upload_id: null }, "bridge")).toBe(false);
    expect(readsFile({ upload_id: null }, "upload")).toBe(true);
  });

  it("word a reason as a computer's or a file's", () => {
    expect(runReason("company_not_loaded", "bridge")?.title).toBe("The company is not open in Tally");
    expect(runReason("CORRUPT_FILE", "bridge")?.title).toBe(runReason("CORRUPT_FILE", "upload")?.title);
    expect(runReason("CORRUPT_FILE", "api")?.title).toBe(runReason("CORRUPT_FILE", "upload")?.title); // a drive's file
  });

  it("walk from asking the computer to handing its answer over", () => {
    const steps = syncSteps(sync({ status: "succeeded", size: 52_000, files: 1, streams: [read] }));
    expect(steps.map((s) => [s.key, s.state])).toEqual([
      ["queued", "done"],
      ["answered", "done"],
      ["read", "done"],
      ["handed_over", "done"],
    ]);
    expect(steps[2]?.note).toContain("received");
    expect(steps[3]?.note).toBe("1 file, each read in a run of its own");
  });

  it("wait at the computer, and say why it was given up", () => {
    const waiting = syncSteps(sync({ status: "running" }));
    expect(waiting.map((s) => s.state)).toEqual(["done", "current", "pending", "pending"]);
    expect(waiting[1]?.note).toContain("waits for a computer that is off");
    const over = syncSteps(sync({ status: "failed", reason: "agent_offline" }));
    expect(over.map((s) => s.state)).toEqual(["done", "failed", "skipped", "skipped"]);
    expect(over[1]?.note).toBe("The computer is offline");
  });

  it("a folder's says what was left there", () => {
    const said = { adapter: "files", seen_before: 41, still_changing: 1, too_large: 0 };
    expect(leftInFolder(said)).toEqual(["41 files DCS had already", "1 file still being written: the next sync takes it"]);
    expect(leftInFolder({ ...said, still_changing: 2, too_large: 1 })[1]).toBe("2 files still being written: the next sync takes them");
    expect(leftInFolder({ adapter: "tally", seen_before: null, still_changing: null, too_large: null })).toEqual([]);
    expect(leftInFolder(null)).toEqual([]);
    expect(syncSteps(sync({ status: "running", bridge: said }))[1]?.note).toBe("It answers once it is on and connected");
    const over = syncSteps(sync({ status: "failed", reason: "unreachable", bridge: said }));
    expect(over[1]?.note).toBe("The folder cannot be reached");
  });

  it("a database's records its tables, as one DCS signs in to itself", () => {
    const said = { adapter: "sql", seen_before: null, still_changing: null, too_large: null };
    const place = { adapter: "sql", agent_id: "a1", resource_id: "r4", company: null, from_day: null, engine: "postgres" };
    const source = { channel: "bridge", files: 0, api: null, database: null, bridge: { ...place, machine, tables: [] } };
    expect(sourceSummary(source)).toBe("DCS Bridge · PostgreSQL on ACCOUNTS-PC");
    expect(chosenTables(source)).toEqual([]);
    expect(chosenTables({ ...source, bridge: { ...source.bridge, tables: null } })).toBeUndefined(); // a Tally's

    const tables: SourceRunStream[] = [
      { ...read, name: "orders", records: 1200 },
      { ...read, name: "day_book", status: "failed", records: 0, reason: "not_found" },
    ];
    const done = sync({ status: "partial", size: 9_000, streams: tables, batch_id: "b1", datasets: 1, bridge: said });
    expect(partWords(done)).toEqual({ one: "table", many: "tables" });
    const steps = syncSteps(done);
    expect(steps.map((s) => [s.key, s.state])).toEqual([
      ["queued", "done"],
      ["answered", "done"],
      ["read", "done"],
      ["recorded", "done"],
    ]);
    expect(steps[2]?.note).toBe("1 table of 2 · 1,200 rows");
    expect(steps[3]?.note).toBe("1 dataset · ready in Data Studio");
    expect(runReason("not_found", "bridge", "sql")?.title).toBe("The table was not found");

    expect(syncSteps(sync({ status: "running", bridge: said }))[1]?.note).toBe("It answers once it is on and connected");
    const over = syncSteps(sync({ status: "failed", reason: "unreachable", bridge: said }));
    expect(over.map((s) => s.state)).toEqual(["done", "failed", "skipped", "skipped"]);
    expect(over[1]?.note).toBe("The database did not answer");
    const same = syncSteps(sync({ status: "succeeded", size: 200, streams: [{ ...read, name: "orders", status: "empty", records: 0 }], bridge: said }));
    expect(same[3]).toMatchObject({ state: "skipped", note: "Nothing new to record" });
  });

  it("finish well with nothing changed", () => {
    const steps = syncSteps(sync({ status: "succeeded", size: 0, files: 0, streams: [{ ...read, status: "empty", pages: 0, records: 0 }] }));
    expect(steps[3]).toMatchObject({ state: "skipped", note: "Nothing changed since the last sync" });
  });

  it("a drive's sync ends by handing its files over too", () => {
    const steps = syncSteps(sync({ channel: "api", status: "succeeded", files: 2, streams: [{ ...read, name: "files", records: 2 }] }));
    expect(steps.map((s) => s.key)).toEqual(["queued", "signed_in", "read", "handed_over"]);
    expect(steps[2]?.note).toBe("2 changed files fetched");
    expect(steps[3]).toMatchObject({ state: "done", note: "2 files, each read in a run of its own" });
  });
});

describe("schedules and freshness (P4-T6a)", () => {
  const schedule = { kind: "default" as const, every_minutes: 60, default_minutes: 60, min_minutes: 60, paused: false };
  const fresh = (state: "fresh" | "stale" | "unknown" | "off", slo: number | null = 120) => ({
    state,
    slo_minutes: slo,
    last_sync_at: "2026-12-20T09:00:00Z",
    stale_since: state === "stale" ? "2026-12-20T11:00:00Z" : null,
  });

  it("says an interval and a span in words", () => {
    expect([15, 60, 120, 90, 1440, 2880].map(intervalText)).toEqual(["15 minutes", "hour", "2 hours", "90 minutes", "day", "2 days"]);
    expect([60, 1440, 180].map(spanText)).toEqual(["an hour", "a day", "3 hours"]);
  });

  it("offers no interval below the panel's shortest, but keeps the one chosen", () => {
    expect(intervalChoices(60)).toEqual([60, 120, 180, 360, 720, 1440]);
    expect(intervalChoices(15)).toEqual([15, 30, 60, 120, 180, 360, 720, 1440]);
    expect(intervalChoices(60, 90)).toEqual([60, 90, 120, 180, 360, 720, 1440]);
  });

  it("says how often a source syncs", () => {
    expect(scheduleText(schedule)).toBe("Every hour (the default)");
    expect(scheduleText({ ...schedule, kind: "custom", every_minutes: 360 })).toBe("Every 6 hours");
    expect(scheduleText({ ...schedule, paused: true })).toBe("Every hour (the default), paused");
    expect(scheduleText({ ...schedule, kind: "off", every_minutes: null })).toBe("Only when someone syncs it");
  });

  it("shows an app's freshness as the API says it", () => {
    expect(freshnessView({ channel: "api", schedule, freshness: fresh("fresh") })).toEqual({
      label: "Fresh",
      tone: "success",
      detail: "Stale after 2 hours without a sync",
    });
    expect(freshnessView({ channel: "api", schedule, freshness: fresh("stale", 60) })).toMatchObject({
      label: "Stale",
      tone: "danger",
      detail: "Stale after an hour without a sync",
    });
    expect(freshnessView({ channel: "api", schedule, freshness: fresh("unknown") }).label).toBe("Not synced yet");
    expect(freshnessView({ channel: "api", schedule: { ...schedule, paused: true }, freshness: fresh("off", null) })).toEqual({
      label: "Paused",
      tone: "neutral",
    });
    expect(freshnessView({ channel: "api", schedule: { ...schedule, kind: "off" }, freshness: fresh("off", null) }).label).toBe(
      "Not scheduled",
    );
  });
});

describe("listText", () => {
  it("puts names in a sentence", () => {
    expect(listText([])).toBe("");
    expect(listText(["payments"])).toBe("payments");
    expect(listText(["payments", "refunds"])).toBe("payments and refunds");
    expect(listText(["payments", "refunds", "line_items"])).toBe("payments, refunds and line items");
  });
});
