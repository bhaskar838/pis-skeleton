/**
 * Paired computers and what DCS reads on them (S-07, S-01, S-08, S-09; P5-T8b, ADR-0164): an agent's state, the
 * software, the folders (P5-T5d, ADR-0168) and the databases (P5-T5b, ADR-0178; an Access file or an ODBC data source
 * too, P5-T5c, ADR-0180) its owner lets DCS read, the Tally companies open there, and why a sync over the Bridge
 * stopped. A computer's addresses, folders' places and passwords are never here: only that computer knows them.
 */
import type { BridgeAgent, BridgeInstaller, BridgeResource, BridgeSource, BridgeSourceIn, TallyCompany } from "@dcs/api-client";

import { SOURCE_NAME_MAX } from "./connectors";
import { TABLE_REASONS } from "./databases";
import { type ReasonText, reasonText, type Tone } from "./ingest";

export const FIRST_DAY = "1990-01-01"; // the API takes no day before it

// ---------------------------------------------------------------- its installers (P5-T6a, ADR-0181)

const SYSTEMS: Record<BridgeInstaller["kind"], string> = {
  msi: "Windows",
  deb: "Debian or Ubuntu",
  rpm: "Red Hat, Fedora or SUSE",
};

/** Which computer an installer is for, in words: `Windows`, `Debian or Ubuntu, ARM processor`. */
export function installerLabel(file: Pick<BridgeInstaller, "kind" | "architecture">): string {
  return `${SYSTEMS[file.kind] ?? file.kind}${file.architecture === "arm64" ? ", ARM processor" : ""}`;
}

/** Windows' first, as most offices need it; then Linux's, ARM last. */
export function installersFor(files: BridgeInstaller[]): { windows: BridgeInstaller[]; linux: BridgeInstaller[] } {
  const ordered = [...files].sort(
    (a, b) => a.architecture.localeCompare(b.architecture) || a.kind.localeCompare(b.kind),
  );
  return { windows: ordered.filter((f) => f.os === "windows"), linux: ordered.filter((f) => f.os === "linux") };
}

// ---------------------------------------------------------------- the computers

export const ADAPTERS: Record<BridgeResource["adapter"], string> = {
  tally: "Tally",
  sql: "Database",
  odbc: "Access or ODBC data source",
  files: "Folder",
  report_spool: "Printed reports",
};

/** Whether it is a folder there, read file by file, and not a program that is asked. */
export function isFolder(adapter: string | null | undefined): boolean {
  return adapter === "files" || adapter === "report_spool";
}

/** Whether it is a database there, whose tables its owner chooses here as in one DCS signs in to itself. An Access file
 * is one, and so is whatever an ODBC driver there reads. */
export function isDatabase(adapter: string | null | undefined): boolean {
  return adapter === "sql" || adapter === "odbc";
}

export function adapterLabel(adapter: string): string {
  return ADAPTERS[adapter as BridgeResource["adapter"]] ?? adapter;
}

/** A pairing code as people read one aloud. The computer's page takes it with or without the dash. */
export function codeText(code: string): string {
  return code.length === 8 ? `${code.slice(0, 4)}-${code.slice(4)}` : code;
}

export function agentState(agent: Pick<BridgeAgent, "online" | "paused">): { label: string; tone: Tone } {
  if (!agent.online) return { label: "Offline", tone: "warning" };
  if (agent.paused) return { label: "Paused on the computer", tone: "warning" };
  return { label: "Online", tone: "success" };
}

/** What the computer runs, in words: the system's own name for itself when it gave one. */
export function systemText(agent: Pick<BridgeAgent, "os" | "os_version">): string {
  return agent.os_version || (agent.os === "windows" ? "Windows" : "Linux");
}

const RESOURCE_STATES: Record<BridgeResource["state"], { label: string; tone: Tone }> = {
  unknown: { label: "Not tried yet", tone: "neutral" },
  ready: { label: "Ready", tone: "success" },
  unreachable: { label: "Does not answer", tone: "warning" },
  unauthorized: { label: "Refuses the sign-in", tone: "danger" },
  driver_missing: { label: "Needs a driver", tone: "danger" },
};

const FOLDER_STATES: Partial<typeof RESOURCE_STATES> = {
  unreachable: { label: "Cannot be reached", tone: "warning" },
  unauthorized: { label: "May not be opened", tone: "danger" },
};

export function resourceState(state: string, adapter?: string): { label: string; tone: Tone } {
  const words = { ...RESOURCE_STATES, ...(isFolder(adapter) ? FOLDER_STATES : {}) };
  return words[state as BridgeResource["state"]] ?? { label: state, tone: "neutral" };
}

/** Where a source can be read: something a paired computer's owner lets DCS read. */
export interface Place {
  agent_id: string;
  resource_id: string;
  label: string;
}

/** The places of one kind: every Tally, every folder of files, every database of one engine, or whatever a driver reads,
 * which names no engine. */
export function placesOf(adapter: string, agents: BridgeAgent[], engine?: string | null): Place[] {
  return agents.flatMap((a) =>
    a.resources
      .filter((r) => r.adapter === adapter && (!engine || !r.engine || r.engine === engine))
      .map((r) => ({ agent_id: a.id, resource_id: r.id, label: `${r.label} on ${a.hostname}` })),
  );
}

export function placeKey(place: Pick<Place, "agent_id" | "resource_id">): string {
  return `${place.agent_id}/${place.resource_id}`;
}

// ---------------------------------------------------------------- a source on one

/** What is read there, in a word. */
function thing(adapter: string): string {
  return isFolder(adapter) ? "folder" : isDatabase(adapter) ? "database" : "Tally";
}

/** How a source's computer stands, as DCS last heard of it. `help` says what to do when a sync cannot run now. */
export function machineState(machine: BridgeSource["machine"], adapter = "tally"): { label: string; tone: Tone; help?: string } {
  const tally = !isFolder(adapter) && !isDatabase(adapter);
  if (!machine) return { label: "No longer paired", tone: "danger", help: "Choose another computer in Settings." };
  if (machine.state === null) {
    return {
      label: "Not allowed there",
      tone: "danger",
      help: `The computer's owner no longer lets DCS read this ${thing(adapter)}. Allow it on the DCS Bridge page there, or choose another in Settings.`,
    };
  }
  const agent = agentState(machine);
  if (!machine.online) return { ...agent, help: "Turn the computer on and connect it to the internet." };
  if (machine.paused) return { ...agent, help: "Resume it on the DCS Bridge page there." };
  if (!tally && ["unreachable", "unauthorized", "driver_missing"].includes(machine.state)) {
    return { ...resourceState(machine.state, adapter), help: bridgeReason(machine.state, adapter)?.help };
  }
  if (machine.state === "unreachable") return { label: "Tally does not answer", tone: "warning", help: "Open Tally on the computer." };
  return machine.state === "unknown" ? { label: "Online", tone: "success" } : resourceState(machine.state);
}

const DAY = /^\d{4}-\d{2}-\d{2}$/;

/** Whether the API would take this as a source's first day: a real day, from 1990 to today. */
export function dayProblem(day: string, today: string): string | undefined {
  if (day === "") return undefined; // the default: this financial year and the two before it
  if (!DAY.test(day) || new Date(`${day}T00:00:00Z`).toJSON()?.slice(0, 10) !== day) return "Choose a day, or leave it empty.";
  if (day < FIRST_DAY) return "Choose a day from 1990 on.";
  if (day > today) return "Choose a day that is not in the future.";
  return undefined;
}

/** Today where the person is, as a date field writes it. */
export function localDay(now: Date = new Date()): string {
  const two = (n: number) => String(n).padStart(2, "0");
  return `${now.getFullYear()}-${two(now.getMonth() + 1)}-${two(now.getDate())}`;
}

function nameProblem(name: string): string | undefined {
  if (name === "") return "Give the source a name.";
  return name.length > SOURCE_NAME_MAX ? `Use at most ${SOURCE_NAME_MAX} characters.` : undefined;
}

/** The body of `POST /v1/sources` for a folder or a database, or what is wrong with its name. Which files are read is
 * said on the computer, where its owner chose the folder; which tables, here, once DCS has looked into the database. */
export function placeBody(
  place: Pick<Place, "agent_id" | "resource_id">,
  typed: string,
): { body: BridgeSourceIn } | { errors: { name: string } } {
  const name = typed.trim();
  const problem = nameProblem(name);
  if (problem) return { errors: { name: problem } };
  return { body: { channel: "bridge", name, agent_id: place.agent_id, resource_id: place.resource_id } };
}

/** The body of `POST /v1/sources` for a Tally company, or what is wrong with the form. */
export function companyBody(input: {
  place: Pick<Place, "agent_id" | "resource_id">;
  company: Pick<TallyCompany, "guid" | "name">;
  name: string;
  fromDay: string;
  today: string;
}): { body: BridgeSourceIn } | { errors: { name?: string; from_day?: string } } {
  const name = input.name.trim();
  const errors: { name?: string; from_day?: string } = {};
  const problem = nameProblem(name);
  if (problem) errors.name = problem;
  const day = dayProblem(input.fromDay, input.today);
  if (day) errors.from_day = day;
  if (Object.keys(errors).length > 0) return { errors };
  return {
    body: {
      channel: "bridge",
      name,
      agent_id: input.place.agent_id,
      resource_id: input.place.resource_id,
      company: { guid: input.company.guid, name: input.company.name },
      from_day: input.fromDay || null,
    },
  };
}

/** A day as people write it, wherever the reader is: a day has no time zone. */
export function dayText(day: string): string {
  const d = new Date(`${day}T00:00:00Z`);
  return Number.isNaN(d.getTime()) ? day : new Intl.DateTimeFormat("en-GB", { dateStyle: "medium", timeZone: "UTC" }).format(d);
}

/** The first day of a source's vouchers in words. */
export function fromDayText(day: string | null | undefined): string {
  return day ? `From ${dayText(day)}` : "This financial year and the two before it";
}

// ---------------------------------------------------------------- why a sync stopped

const PAUSED = { title: "Paused on the computer", help: "Someone paused DCS Bridge there. Resume it on its page on that computer." };

/** What a sync over the Bridge stopped with, by code (never the software's own words): Tally's, and what is the same
 * for whatever is read. */
export const BRIDGE_REASONS: Record<string, ReasonText> = {
  agent_offline: {
    title: "The computer is offline",
    help: "DCS has not heard from it. Check that it is on and has internet, and that the DCS Bridge service runs.",
  },
  agent_paused: PAUSED, // DCS's word for it, and the computer's own
  paused: PAUSED,
  agent_busy: { title: "The computer was busy", help: "It was still reading something else and never began this sync. Try again later." },
  agent_revoked: { title: "The computer is no longer paired", help: "Choose another paired computer in the source's settings." },
  resource_not_offered: {
    title: "Not allowed on the computer",
    help: "Its owner no longer lets DCS read this Tally. Allow it on the DCS Bridge page there, or choose another in the source's settings.",
  },
  company_not_loaded: {
    title: "The company is not open in Tally",
    help: "Open the company in Tally on that computer and leave it open, then sync again. DCS never opens a company itself.",
  },
  unreachable: {
    title: "Tally did not answer",
    help: "Open Tally on that computer, and check that its connectivity setting lets it act as a server on the port DCS Bridge asks.",
  },
  unauthorized: { title: "The sign-in was refused", help: "The software refused the sign-in saved on that computer. Correct it on the DCS Bridge page there." },
  driver_missing: { title: "A driver is missing", help: "Install the driver the software needs on that computer." },
  timed_out: { title: "It took too long", help: "The computer began but did not finish in time. The next sync asks again." },
  deadline_passed: { title: "It took too long", help: "The computer had no time left to finish. The next sync asks again." },
  stopped_on_computer: { title: "Stopped on the computer", help: "Someone stopped this sync on the DCS Bridge page there." },
  source_error: { title: "Tally had a problem", help: "It answered with an error of its own. Check the company opens normally in Tally, then sync again." },
  spool_full: { title: "The computer's disk is full", help: "DCS Bridge had no room left to keep what it read. Free some space there." },
  file_too_large: { title: "Too much at once", help: "One part of the answer is larger than DCS takes. Choose a later first day in the source's settings." },
  too_much_data: { title: "Too much at once", help: "The answer is larger than one sync may bring. Choose a later first day in the source's settings." },
  unsupported: { title: "DCS Bridge is too old", help: "The version on that computer cannot do this yet. Install the newest one there." },
  not_valid: { title: "The settings do not fit", help: "The computer could not use what DCS asked for. Check the source's settings." },
  broken_answer: { title: "The answer arrived damaged", help: "DCS kept nothing of it. The next sync reads it again." },
  agent_error: { title: "DCS Bridge had a problem", help: "The log on its page on that computer says more. The next sync asks again." },
  run_ended: { title: "The sync ended", help: "The sync ended before the computer answered." },
  connector_unknown: { title: "Not available", help: "This release does not read this software." },
  source_paused: { title: "Source paused", help: "The source was paused before the sync began." },
  source_deleted: { title: "Source removed", help: "The source was removed before the sync began." },
};

/** The same codes where a folder is read. */
export const FOLDER_REASONS: Record<string, ReasonText> = {
  resource_not_offered: {
    title: "Not allowed on the computer",
    help: "Its owner no longer lets DCS read this folder. Allow it on the DCS Bridge page there, or choose another in the source's settings.",
  },
  unreachable: {
    title: "The folder cannot be reached",
    help: "It was moved or renamed, or the computer or disk that holds it is off. Check it on the DCS Bridge page on that computer.",
  },
  unauthorized: {
    title: "DCS Bridge may not open it",
    help: "The computer, or the one that shares the folder, refuses DCS Bridge. Check the folder's permissions there, or the user name and password saved on the DCS Bridge page.",
  },
  source_error: { title: "Something in the folder could not be read", help: "The disk or the network gave an error. The next sync tries it again." },
  file_too_large: { title: "A file is too large", help: "It is larger than DCS takes in one file. Export it in smaller parts, by month or by branch." },
  too_much_data: { title: "Too much at once", help: "The folder sent more than one sync may bring. The DCS team can help you split it." },
  too_many_files: {
    title: "More files than one sync takes",
    help: "The next sync goes on with the rest. If this source stops here every time, offer DCS a folder with fewer files in it.",
  },
};

const NO_TABLE = {
  title: "The table was not found",
  help: "It was renamed or removed, or the database's user may no longer see it. Look again on the Tables tab.",
};
const NOT_ITS_TABLE = {
  title: "Not allowed to read it",
  help: "The user saved on that computer may not read this table. Give that user the right to read it.",
};
const DATABASE_TROUBLE = { title: "The database had a problem", help: "It answered with an error of its own. The next sync tries again." };
const CHOICE_UNFIT = {
  title: "The choice no longer fits the table",
  help: "Its key changed, or the column its changes are read by. Look again on the Tables tab, and choose anew.",
};

/** The same codes where a database is read: the sync's, the computer's for one table, and DCS's own for one. */
export const OFFICE_DATABASE_REASONS: Record<string, ReasonText> = {
  resource_not_offered: {
    title: "Not allowed on the computer",
    help: "Its owner no longer lets DCS read this database. Allow it on the DCS Bridge page there, or choose another in the source's settings.",
  },
  unreachable: {
    title: "The database did not answer",
    help: "Check that it runs, and that the address saved on the DCS Bridge page on that computer is right. That page says what else to look at.",
  },
  unauthorized: {
    title: "The database refused the sign-in",
    help: "It did not accept the user and password saved on that computer. Correct them on the DCS Bridge page there.",
  },
  table_not_found: NO_TABLE, // the computer's word for it, and DCS's own
  not_found: NO_TABLE,
  forbidden: NOT_ITS_TABLE,
  source_error: DATABASE_TROUBLE,
  vendor_error: DATABASE_TROUBLE,
  not_valid: CHOICE_UNFIT,
  invalid_settings: CHOICE_UNFIT,
  file_too_large: { title: "A row is too large", help: "One row of the table holds more than DCS takes at once. The DCS team can help you read the rest of it." },
  too_much_data: { title: "Too much at once", help: "The database sent more than one sync may bring. Choose fewer tables, or a column to read their changes by." },
  ...TABLE_REASONS,
};

/** And where a driver there reads: an Access file, or an ODBC data source. */
export const ODBC_REASONS: Record<string, ReasonText> = {
  ...OFFICE_DATABASE_REASONS,
  unreachable: {
    title: "It could not be opened",
    help: "The Access file was moved or renamed, or another program keeps it to itself. Or the data source's server does not answer, or refused the user or password: not every driver says which. Check it on the DCS Bridge page on that computer.",
  },
  unauthorized: {
    title: "The sign-in was refused",
    help: "The user or password saved on that computer was not accepted. Correct it on the DCS Bridge page there.",
  },
  driver_missing: {
    title: "A driver is missing",
    help: "That computer has no driver for it. For an Access file, install Microsoft's Access Database Engine there; for a data source, the driver its software came with.",
  },
};

/** What each kind of thing that is read has words of its own for. Tally's are the general ones. */
function wordsOf(adapter: string | null | undefined): Record<string, ReasonText> {
  if (adapter === "odbc") return ODBC_REASONS;
  return isFolder(adapter) ? FOLDER_REASONS : isDatabase(adapter) ? OFFICE_DATABASE_REASONS : {};
}

function worded(words: Record<string, ReasonText>, code: string): ReasonText | undefined {
  return Object.prototype.hasOwnProperty.call(words, code) ? words[code] : undefined;
}

/** `adapter`: what is read there, for the words that differ. */
export function bridgeReason(code: string | null | undefined, adapter?: string | null): ReasonText | undefined {
  if (!code) return undefined;
  const said =
    worded(wordsOf(adapter), code) ?? worded(BRIDGE_REASONS, code) ?? worded(FOLDER_REASONS, code) ?? worded(OFFICE_DATABASE_REASONS, code);
  if (said) return said;
  return /^[A-Z]/.test(code) ? reasonText(code) : { title: "Stopped", help: `The sync stopped (${code}).` };
}

// ---------------------------------------------------------------- the companies

/** What S-07 says about the companies it asked for, when there is no list to choose from. */
export function companiesMessage(answer: {
  companies: unknown[];
  reason: string | null;
  looking: boolean;
}): { tone: "info" | "warning"; title: string; help: string } | undefined {
  if (answer.looking) return { tone: "info", title: "Still asking", help: "The computer has not answered yet. Ask again in a minute." };
  const reason = bridgeReason(answer.reason);
  if (reason) return { tone: "warning", title: reason.title, help: reason.help };
  if (answer.companies.length > 0) return undefined;
  return {
    tone: "warning",
    title: "No company is open in Tally",
    help: "Open the companies DCS should read in Tally on that computer, then ask again. Tally names only the ones that are open.",
  };
}
