import type { BridgeAgent, BridgeResource, BridgeSource } from "@dcs/api-client";
import { describe, expect, it } from "vitest";

import {
  adapterLabel,
  agentState,
  BRIDGE_REASONS,
  bridgeReason,
  codeText,
  companiesMessage,
  companyBody,
  dayProblem,
  dayText,
  FOLDER_REASONS,
  fromDayText,
  isDatabase,
  isFolder,
  localDay,
  machineState,
  OFFICE_DATABASE_REASONS,
  placeBody,
  placeKey,
  placesOf,
  resourceState,
  systemText,
} from "./bridge";
import { DATABASE_REASONS } from "./databases";

function resource(extra: Partial<BridgeResource> = {}): BridgeResource {
  return { id: "r1", adapter: "tally", label: "Tally", state: "ready", engine: null, ...extra };
}

function agent(extra: Partial<BridgeAgent> = {}): BridgeAgent {
  return {
    id: "a1",
    hostname: "ACCOUNTS-PC",
    os: "windows",
    os_version: "Windows 11 Pro",
    architecture: "amd64",
    version: "0.1.0",
    online: true,
    overdue: false,
    paused: false,
    last_seen_at: "2026-12-24T09:00:00Z",
    paired_at: "2026-12-20T09:00:00Z",
    resources: [resource()],
    ...extra,
  };
}

type Machine = NonNullable<BridgeSource["machine"]>;
const machine = (extra: Partial<Machine> = {}): Machine => ({
  hostname: "ACCOUNTS-PC",
  label: "Tally",
  online: true,
  paused: false,
  state: "ready",
  ...extra,
});

describe("paired computers", () => {
  it("says whether one can be reached: off before paused", () => {
    expect(agentState(agent()).label).toBe("Online");
    expect(agentState(agent({ paused: true })).label).toBe("Paused on the computer");
    expect(agentState(agent({ online: false, paused: true })).label).toBe("Offline");
  });

  it("names its system as the system does, or by its kind", () => {
    expect(systemText(agent())).toBe("Windows 11 Pro");
    expect(systemText(agent({ os_version: "" }))).toBe("Windows");
    expect(systemText(agent({ os: "linux", os_version: "" }))).toBe("Linux");
  });

  it("words what its owner allows", () => {
    expect([adapterLabel("tally"), adapterLabel("files"), adapterLabel("newer")]).toEqual(["Tally", "Folder", "newer"]);
    expect(resourceState("unreachable")).toEqual({ label: "Does not answer", tone: "warning" });
    expect(resourceState("newer")).toEqual({ label: "newer", tone: "neutral" });
    expect(resourceState("unreachable", "files").label).toBe("Cannot be reached");
    expect(resourceState("ready", "files").label).toBe("Ready");
    expect(["files", "report_spool", "tally", "sql", undefined].map(isFolder)).toEqual([true, true, false, false, false]);
    expect(["sql", "odbc", "tally", "files", null].map(isDatabase)).toEqual([true, true, false, false, false]);
  });

  it("writes a pairing code as it is read aloud", () => {
    expect(codeText("ABCD2345")).toBe("ABCD-2345");
    expect(codeText("ABC")).toBe("ABC");
  });

  it("offers every place of one kind on every computer, and nothing else", () => {
    const agents = [
      agent({ resources: [resource(), resource({ id: "r2", adapter: "files", label: "Exports" })] }),
      agent({ id: "a2", hostname: "BRANCH", resources: [resource({ id: "r3", label: "Tally 2" })] }),
      agent({ id: "a3", resources: [] }),
    ];
    const places = placesOf("tally", agents);
    expect(places.map((p) => p.label)).toEqual(["Tally on ACCOUNTS-PC", "Tally 2 on BRANCH"]);
    expect(places.map(placeKey)).toEqual(["a1/r1", "a2/r3"]);
    expect(placesOf("files", agents).map((p) => p.label)).toEqual(["Exports on ACCOUNTS-PC"]);
  });

  it("offers a database only the places of its own engine", () => {
    const shop = resource({ id: "r4", adapter: "sql", label: "Shop", engine: "postgres" });
    const agents = [agent({ resources: [shop, resource({ id: "r5", adapter: "sql", label: "Stock", engine: "mssql" })] })];
    expect(placesOf("sql", agents, "postgres").map((p) => p.label)).toEqual(["Shop on ACCOUNTS-PC"]);
    expect(placesOf("sql", agents)).toHaveLength(2);
  });

  it("offers an Access file every place a driver reads, which names no engine", () => {
    const file = resource({ id: "r6", adapter: "odbc", label: "billing.mdb" });
    const shop = resource({ id: "r4", adapter: "sql", label: "Shop", engine: "postgres" });
    expect(placesOf("odbc", [agent({ resources: [shop, file] })], "odbc").map((p) => p.label)).toEqual(["billing.mdb on ACCOUNTS-PC"]);
  });
});

describe("a source's computer", () => {
  it("says what is in the way, and what to do about it", () => {
    expect(machineState(null)).toMatchObject({ label: "No longer paired", tone: "danger" });
    expect(machineState(machine({ state: null }))).toMatchObject({ label: "Not allowed there", tone: "danger" });
    expect(machineState(machine({ online: false }))).toMatchObject({ label: "Offline", help: expect.stringContaining("Turn the computer on") });
    expect(machineState(machine({ paused: true }))).toMatchObject({ label: "Paused on the computer", help: expect.stringContaining("Resume") });
    expect(machineState(machine({ state: "unreachable" }))).toMatchObject({ label: "Tally does not answer", help: "Open Tally on the computer." });
    expect(machineState(machine({ state: "driver_missing" })).label).toBe("Needs a driver");
    expect(machineState(machine({ state: null }), "files").help).toContain("this folder");
    expect(machineState(machine({ state: "unreachable" }), "files")).toEqual({
      label: "Cannot be reached",
      tone: "warning",
      help: FOLDER_REASONS.unreachable?.help,
    });
    expect(machineState(machine({ state: "unauthorized" }), "report_spool")).toMatchObject({ label: "May not be opened", tone: "danger" });
  });

  it("speaks of a database where one is read", () => {
    expect(machineState(machine({ state: null }), "sql").help).toContain("this database");
    expect(machineState(machine({ state: "unreachable" }), "sql")).toEqual({
      label: "Does not answer",
      tone: "warning",
      help: OFFICE_DATABASE_REASONS.unreachable?.help,
    });
    expect(machineState(machine({ state: "unauthorized" }), "sql")).toEqual({
      label: "Refuses the sign-in",
      tone: "danger",
      help: OFFICE_DATABASE_REASONS.unauthorized?.help,
    });
    expect(machineState(machine(), "sql")).toEqual({ label: "Ready", tone: "success" });
    expect(machineState(machine({ state: "driver_missing" }), "odbc")).toEqual({
      label: "Needs a driver",
      tone: "danger",
      help: expect.stringContaining("Access Database Engine"),
    });
  });

  it("asks nothing of anybody when it can be read", () => {
    expect(machineState(machine())).toEqual({ label: "Ready", tone: "success" });
    expect(machineState(machine({ state: "unknown" }))).toEqual({ label: "Online", tone: "success" });
  });
});

describe("a company as a source", () => {
  const input = {
    place: { agent_id: "a1", resource_id: "r1" },
    company: { guid: "g-1", name: "Acme Traders" },
    name: " Acme Traders ",
    fromDay: "",
    today: "2026-12-24",
  };

  it("is read from the default day unless one is chosen", () => {
    expect(companyBody(input)).toEqual({
      body: {
        channel: "bridge",
        name: "Acme Traders",
        agent_id: "a1",
        resource_id: "r1",
        company: { guid: "g-1", name: "Acme Traders" },
        from_day: null,
      },
    });
    expect(companyBody({ ...input, fromDay: "2024-04-01" })).toMatchObject({ body: { from_day: "2024-04-01" } });
  });

  it("needs a name that fits and a day that can be", () => {
    expect(companyBody({ ...input, name: "  ", fromDay: "2027-01-01" })).toEqual({
      errors: { name: "Give the source a name.", from_day: "Choose a day that is not in the future." },
    });
    expect(companyBody({ ...input, name: "x".repeat(121) })).toEqual({ errors: { name: "Use at most 120 characters." } });
  });

  it("takes a real day from 1990 to today, or none", () => {
    expect(dayProblem("", "2026-12-24")).toBeUndefined();
    expect(dayProblem("2026-12-24", "2026-12-24")).toBeUndefined();
    expect(dayProblem("1989-12-31", "2026-12-24")).toBe("Choose a day from 1990 on.");
    for (const bad of ["2026-02-30", "01/04/2024", "2024-13-01"]) {
      expect(dayProblem(bad, "2026-12-24"), bad).toBe("Choose a day, or leave it empty.");
    }
  });

  it("writes days without moving them to another time zone", () => {
    expect(localDay(new Date(2026, 0, 5, 23, 59))).toBe("2026-01-05");
    expect(dayText("2024-04-01")).toBe("1 Apr 2024");
    expect(dayText("soon")).toBe("soon");
    expect(fromDayText("2024-04-01")).toBe("From 1 Apr 2024");
    expect(fromDayText(null)).toBe("This financial year and the two before it");
  });
});

describe("a folder or a database as a source", () => {
  it("has a name and a place, and nothing else of its own", () => {
    const place = { agent_id: "a1", resource_id: "r3", label: "Exports on STORE" };
    expect(placeBody(place, " Exports ")).toEqual({ body: { channel: "bridge", name: "Exports", agent_id: "a1", resource_id: "r3" } });
    expect(placeBody(place, " ")).toEqual({ errors: { name: "Give the source a name." } });
    expect(placeBody(place, "x".repeat(121))).toEqual({ errors: { name: "Use at most 120 characters." } });
  });
});

describe("why a sync over the Bridge stopped", () => {
  it("has words for every reason a computer or DCS can give", () => {
    // the agent's (JobReason), the relay's and the acquire worker's, as `bridge_job.reason` and a run keep them; and a
    // table's (P5-T5b), as a job says it and as a run keeps it beside the table (`acquire_worker.tables.REASONS`).
    const codes = [
      "table_not_found", "table_too_large", "key_not_unique", "not_found", "forbidden", "vendor_error", "invalid_settings", "no_tables",
      "unsupported", "not_valid", "resource_not_offered", "paused", "deadline_passed", "spool_full", "unreachable", "unauthorized",
      "driver_missing", "timed_out", "source_error", "company_not_loaded",
      "file_too_large", "too_many_files", "agent_error", "too_much_data", "agent_revoked", "agent_paused", "agent_offline",
      "agent_busy", "broken_answer", "stopped_on_computer", "run_ended", "connector_unknown", "source_paused", "source_deleted",
    ];
    for (const code of codes) expect(bridgeReason(code)?.title, code).not.toBe("Stopped");
    const worded = [BRIDGE_REASONS, FOLDER_REASONS, OFFICE_DATABASE_REASONS].flatMap((words) => Object.keys(words));
    expect([...new Set(worded)].sort()).toEqual([...codes].sort());
  });

  it("never speaks of Tally where a folder is read", () => {
    const words = [...Object.keys(BRIDGE_REASONS), ...Object.keys(FOLDER_REASONS)]
      .filter((code) => code !== "company_not_loaded") // only a Tally has one
      .map((code) => JSON.stringify(bridgeReason(code, "files")));
    for (const text of words) expect(text).not.toMatch(/Tally|first day/);
    expect(bridgeReason("unreachable", "tally")?.title).toBe("Tally did not answer");
    expect(bridgeReason("too_many_files")?.title).toBe("More files than one sync takes");
  });

  it("nor where a database is", () => {
    const codes = [...Object.keys(BRIDGE_REASONS), ...Object.keys(OFFICE_DATABASE_REASONS)].filter((code) => code !== "company_not_loaded");
    for (const code of codes) {
      for (const adapter of ["sql", "odbc"]) {
        const text = JSON.stringify(bridgeReason(code, adapter));
        expect(text, code).not.toMatch(/Tally|first day|folder|snippet|DCS's address/);
      }
    }
    expect(bridgeReason("unreachable", "odbc")?.help).toContain("Access file");
    expect(bridgeReason("table_not_found", "odbc")).toBe(bridgeReason("table_not_found", "sql"));
    expect(bridgeReason("unreachable", "sql")?.title).toBe("The database did not answer");
    expect(bridgeReason("table_too_large", "sql")).toBe(DATABASE_REASONS.table_too_large);
    expect(bridgeReason("agent_offline", "sql")?.title).toBe("The computer is offline"); // the same for whatever is read
  });

  it("reads a file's reasons too, and never shows an empty one", () => {
    expect(bridgeReason("INTERNAL_ERROR")?.title).toBe("Something went wrong on our side");
    expect(bridgeReason("something_newer")).toEqual({ title: "Stopped", help: "The sync stopped (something_newer)." });
    expect(bridgeReason("constructor")?.title).toBe("Stopped");
    expect(bridgeReason(null)).toBeUndefined();
  });
});

describe("the companies open in Tally", () => {
  const answer = { companies: [] as unknown[], reason: null as string | null, looking: false };

  it("needs no words when there are some", () => {
    expect(companiesMessage({ ...answer, companies: [{}] })).toBeUndefined();
  });

  it("says why there are none", () => {
    expect(companiesMessage(answer)?.title).toBe("No company is open in Tally");
    expect(companiesMessage({ ...answer, looking: true })?.title).toBe("Still asking");
    expect(companiesMessage({ ...answer, reason: "agent_offline" })?.title).toBe("The computer is offline");
  });
});
