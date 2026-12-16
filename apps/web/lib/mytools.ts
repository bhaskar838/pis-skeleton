/**
 * T-04 my tools (SPEC §9.2 T-04; P3-T9c2, ADR-0098, ADR-0099): the toolkit's schedules in words and the schedule
 * editor's choices (P3-T7d3, ADR-0103 §5), the month's sandbox minutes against the quota (ADR-0104), and the run form
 * drawn from a tool's `params_schema`. The forms only help: the API checks a schedule's cron and a run's parameters
 * (ADR-0089) and its refusal is shown as it words it. A schema's titles and descriptions are the tool's words: text.
 */
import type { ToolSchedule, ToolScheduleChange } from "@dcs/api-client";


const DAYS = ["Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"];
const NUMBER = /^\d{1,2}$/;

function time(minute: string, hour: string): string | null {
  if (!NUMBER.test(minute) || !NUMBER.test(hour)) return null;
  const [m, h] = [Number(minute), Number(hour)];
  return m < 60 && h < 24 ? `${String(h).padStart(2, "0")}:${String(m).padStart(2, "0")}` : null;
}

/** A five-field cron in words, for the common shapes; any other is shown as it is. */
export function cronText(cron: string): string {
  const parts = cron.trim().split(/\s+/);
  if (parts.length === 5) {
    const [minute, hour, dom, month, dow] = parts as [string, string, string, string, string];
    const at = time(minute, hour);
    if (at && month === "*") {
      if (dom === "*" && dow === "*") return `Every day at ${at}`;
      if (dom === "*" && dow === "1-5") return `Every weekday at ${at}`;
      if (dom === "*" && /^[0-7]$/.test(dow)) return `Every ${DAYS[Number(dow)]} at ${at}`;
      if (dow === "*" && NUMBER.test(dom) && Number(dom) >= 1 && Number(dom) <= 31) {
        return `On day ${Number(dom)} of every month at ${at}`;
      }
    }
    if (hour === "*" && dom === "*" && month === "*" && dow === "*" && NUMBER.test(minute) && Number(minute) < 60) {
      return `Every hour at ${String(Number(minute)).padStart(2, "0")} minutes past`;
    }
  }
  return `On the schedule ${cron}`;
}

export type FieldKind = "text" | "integer" | "number" | "boolean" | "select" | "date";

export interface ParamField {
  name: string;
  label: string;
  description: string | null;
  kind: FieldKind;
  required: boolean;
  defaultValue: string | boolean | null;
  options: string[];
  min: number | null;
  max: number | null;
  maxLength: number | null;
}

type Schema = Record<string, unknown>;

function isSchema(v: unknown): v is Schema {
  return typeof v === "object" && v !== null && !Array.isArray(v);
}

const num = (v: unknown): number | null => (typeof v === "number" && Number.isFinite(v) ? v : null);
const str = (v: unknown): string | null => (typeof v === "string" && v.length > 0 ? v : null);

function words(name: string): string {
  const w = name.replaceAll("_", " ");
  return w.charAt(0).toUpperCase() + w.slice(1);
}

/** A property the form can draw, or null when it needs the JSON form. */
function field(name: string, p: unknown, required: boolean): ParamField | null {
  if (!isSchema(p)) return null;
  const base = {
    name,
    label: str(p.title) ?? words(name),
    description: str(p.description),
    required,
    options: [] as string[],
    min: null as number | null,
    max: null as number | null,
    maxLength: null as number | null,
  };
  const known = new Set(["type", "title", "description", "default", "minimum", "maximum", "maxLength", "minLength", "enum", "format", "pattern", "examples"]);
  if (Object.keys(p).some((k) => !known.has(k))) return null;
  const dflt = p.default;
  if (Array.isArray(p.enum)) {
    if (p.type !== "string" || !p.enum.every((e): e is string => typeof e === "string") || p.enum.length === 0) return null;
    return { ...base, kind: "select", options: p.enum, defaultValue: typeof dflt === "string" ? dflt : null };
  }
  switch (p.type) {
    case "string":
      return {
        ...base,
        kind: p.format === "date" ? "date" : "text",
        defaultValue: typeof dflt === "string" ? dflt : null,
        maxLength: num(p.maxLength),
      };
    case "integer":
    case "number":
      return {
        ...base,
        kind: p.type,
        defaultValue: typeof dflt === "number" ? String(dflt) : null,
        min: num(p.minimum),
        max: num(p.maximum),
      };
    case "boolean":
      return { ...base, kind: "boolean", defaultValue: typeof dflt === "boolean" ? dflt : false };
    default:
      return null;
  }
}

/**
 * The form for a params schema: one field per top-level property when every one is a plain string, number, integer,
 * boolean, string choice or date; otherwise `simple` is false and the page asks for the parameters as JSON.
 */
export function paramFields(schema: unknown): { fields: ParamField[]; simple: boolean } {
  if (!isSchema(schema) || Object.keys(schema).length === 0) return { fields: [], simple: true };
  if (schema.type !== "object") return { fields: [], simple: false };
  const props = isSchema(schema.properties) ? schema.properties : {};
  const required = new Set(Array.isArray(schema.required) ? schema.required.filter((r) => typeof r === "string") : []);
  const fields: ParamField[] = [];
  for (const [name, p] of Object.entries(props)) {
    const f = field(name, p, required.has(name));
    if (!f) return { fields: [], simple: false };
    fields.push(f);
  }
  return { fields, simple: true };
}

/** The defaults a schema names, as the JSON form's starting text. */
export function defaultParams(schema: unknown): Record<string, unknown> {
  const props = isSchema(schema) && isSchema(schema.properties) ? schema.properties : {};
  return Object.fromEntries(
    Object.entries(props).flatMap(([name, p]) => (isSchema(p) && "default" in p ? [[name, p.default]] : [])),
  );
}

export type Values = Record<string, string | boolean | undefined>;

/** The form's values as parameters, or what is wrong with each field. Empty optional fields are left out. */
export function readParams(
  fields: ParamField[],
  values: Values,
): { params: Record<string, unknown>; errors: Record<string, string> } {
  const params: Record<string, unknown> = {};
  const errors: Record<string, string> = {};
  for (const f of fields) {
    const raw = values[f.name];
    if (f.kind === "boolean") {
      params[f.name] = raw === true;
      continue;
    }
    const text = typeof raw === "string" ? raw : "";
    if (text.trim() === "") {
      if (f.required) errors[f.name] = "Required.";
      continue;
    }
    if (f.kind === "integer" || f.kind === "number") {
      const n = Number(text.trim());
      if (!Number.isFinite(n) || (f.kind === "integer" && !Number.isInteger(n))) {
        errors[f.name] = f.kind === "integer" ? "A whole number." : "A number.";
      } else if (f.min !== null && n < f.min) {
        errors[f.name] = `At least ${f.min}.`;
      } else if (f.max !== null && n > f.max) {
        errors[f.name] = `At most ${f.max}.`;
      } else {
        params[f.name] = n;
      }
      continue;
    }
    if (f.kind === "select" && !f.options.includes(text)) {
      errors[f.name] = "Choose one of the options.";
    } else if (f.maxLength !== null && text.length > f.maxLength) {
      errors[f.name] = `At most ${f.maxLength} characters.`;
    } else {
      params[f.name] = text;
    }
  }
  return { params, errors };
}

export const PARAMS_MAX = 16_000;

/** The JSON form's text as parameters: an object, at most `PARAMS_MAX` characters. */
export function parseParams(text: string): { params: Record<string, unknown> } | { error: string } {
  if (text.length > PARAMS_MAX) return { error: `The parameters are longer than ${PARAMS_MAX} characters.` };
  try {
    const value: unknown = JSON.parse(text.trim() === "" ? "{}" : text);
    return isSchema(value) ? { params: value } : { error: "The parameters must be a JSON object." };
  } catch {
    return { error: "The parameters are not valid JSON." };
  }
}

// ---------------------------------------------------------------- schedules (P3-T7d3, ADR-0103)

/** A tool's schedule in words: what runs when, in which time zone, and why it waits when it cannot run. */
export function scheduleText(schedule: ToolSchedule, paused: boolean): string {
  if (schedule.blocked === "needs_params") {
    return "Scheduled runs wait: this version needs parameters, which a scheduled run cannot give. Start its runs here.";
  }
  if (schedule.blocked === "invalid_cron") return "Scheduled runs wait: the tool's own schedule is out of range.";
  if (!schedule.cron) {
    return schedule.kind === "off" ? "No scheduled runs: it runs when someone starts it." : "Runs only when someone starts it.";
  }
  const whose = schedule.kind === "custom" ? "your schedule" : "the tool's own schedule";
  const words = `${cronText(schedule.cron)} (${schedule.timezone}), ${whose}`;
  return paused ? `${words}. Paused with the tool.` : `${words}.`;
}

export type Repeat = "daily" | "weekdays" | "weekly" | "monthly" | "hourly" | "cron";

export const REPEATS: { value: Repeat; label: string }[] = [
  { value: "daily", label: "Every day" },
  { value: "weekdays", label: "Every weekday" },
  { value: "weekly", label: "Every week" },
  { value: "monthly", label: "Every month" },
  { value: "hourly", label: "Every hour" },
  { value: "cron", label: "A cron of my own" },
];

export const WEEKDAYS = DAYS.slice(0, 7); // 0 Sunday … 6 Saturday, as cron counts them

/** The editor's state: whose schedule, and for the organisation's own, how it repeats. */
export interface ScheduleDraft {
  kind: ToolSchedule["kind"];
  repeat: Repeat;
  time: string; // HH:MM
  minute: string; // past the hour, for hourly
  weekday: string; // 0–6
  day: string; // 1–31
  cron: string;
}

const PLAIN = /^\d{1,2}$/;

/** How an organisation's cron repeats, when it is one the editor builds; else it is edited as a cron. */
export function draftOf(schedule: ToolSchedule): ScheduleDraft {
  const draft: ScheduleDraft = {
    kind: schedule.kind,
    repeat: "daily",
    time: "06:00",
    minute: "0",
    weekday: "1",
    day: "1",
    cron: schedule.kind === "custom" && schedule.cron ? schedule.cron : "",
  };
  if (schedule.kind !== "custom" || !schedule.cron) return draft;
  const parts = schedule.cron.split(" ");
  const [minute, hour, dom, month, dow] = parts as [string, string, string, string, string];
  const at = parts.length === 5 ? time(minute, hour) : null;
  if (parts.length === 5 && hour === "*" && dom === "*" && month === "*" && dow === "*" && PLAIN.test(minute)) {
    return { ...draft, repeat: "hourly", minute: String(Number(minute)) };
  }
  if (!at || month !== "*") return { ...draft, repeat: "cron" };
  if (dom === "*" && dow === "*") return { ...draft, repeat: "daily", time: at };
  if (dom === "*" && dow === "1-5") return { ...draft, repeat: "weekdays", time: at };
  if (dom === "*" && /^[0-6]$/.test(dow)) return { ...draft, repeat: "weekly", time: at, weekday: dow };
  if (dow === "*" && PLAIN.test(dom) && Number(dom) >= 1 && Number(dom) <= 31) {
    return { ...draft, repeat: "monthly", time: at, day: String(Number(dom)) };
  }
  return { ...draft, repeat: "cron" };
}

const FIELDS: [string, number, number][] = [
  ["minute", 0, 59],
  ["hour", 0, 23],
  ["day of the month", 1, 31],
  ["month", 1, 12],
  ["day of the week", 0, 6],
];
const PART = /^(\*|(\d{1,2})(?:-(\d{1,2}))?)(?:\/(\d{1,2}))?$/;

/** What is wrong with an organisation's cron, in words, as control-api checks it (ADR-0103); null when nothing. */
export function cronProblem(cron: string): string | null {
  if (cron.length > 64) return "A schedule is at most 64 characters.";
  const fields = cron.split(" ");
  if (fields.length !== 5) return "A schedule has five fields: minute, hour, day of the month, month and day of the week.";
  for (const [i, value] of fields.entries()) {
    const [name, low, high] = FIELDS[i] as [string, number, number];
    for (const part of value.split(",")) {
      const found = PART.exec(part);
      if (!found) return `The ${name} field is not a number, a range, a list or *.`;
      const numbers = [found[2], found[3]].filter((n): n is string => n !== undefined).map(Number);
      if (numbers.some((n) => n < low || n > high)) return `The ${name} field takes ${low} to ${high}.`;
      if (numbers.length === 2 && (numbers[0] as number) > (numbers[1] as number)) {
        return `A range in the ${name} field runs from low to high.`;
      }
      if (found[4] !== undefined && Number(found[4]) === 0) return `A step in the ${name} field is at least 1.`;
    }
  }
  if (!/^\d+$/.test(fields[0] as string)) return "A schedule runs at most once an hour: give its minute as one number.";
  return null;
}

function clock(hhmm: string): [number, number] | null {
  const found = /^(\d{1,2}):(\d{2})$/.exec(hhmm);
  if (!found) return null;
  const [h, m] = [Number(found[1]), Number(found[2])];
  return h < 24 && m < 60 ? [h, m] : null;
}

/** The change the editor asks for, or what is wrong with it. */
export function scheduleChange(draft: ScheduleDraft): { change: ToolScheduleChange } | { error: string } {
  if (draft.kind !== "custom") return { change: { kind: draft.kind } };
  let cron: string;
  if (draft.repeat === "cron") {
    cron = draft.cron.trim().split(/\s+/).join(" ");
  } else if (draft.repeat === "hourly") {
    const m = Number(draft.minute);
    if (!PLAIN.test(draft.minute) || m > 59) return { error: "Choose a minute from 0 to 59." };
    cron = `${m} * * * *`;
  } else {
    const at = clock(draft.time);
    if (!at) return { error: "Choose a time of day." };
    const [h, m] = at;
    const tail =
      draft.repeat === "daily"
        ? "* * *"
        : draft.repeat === "weekdays"
          ? "* * 1-5"
          : draft.repeat === "weekly"
            ? `* * ${draft.weekday}`
            : `${draft.day} * *`;
    cron = `${m} ${h} ${tail}`;
  }
  const problem = cronProblem(cron);
  return problem ? { error: problem } : { change: { kind: "custom", cron } };
}

// ---------------------------------------------------------------- sandbox minutes (ADR-0104)

export interface MinutesView {
  text: string;
  /** null below 80% of the quota. */
  notice: { tone: "warning" | "danger"; text: string } | null;
}

/** The month's sandbox minutes against the quota, and a notice from 80%. */
export function minutesView(used: number, quota: number): MinutesView {
  const text = `${used} of ${quota} sandbox ${quota === 1 ? "minute" : "minutes"} used this month (UTC)`;
  if (used >= quota) {
    return {
      text,
      notice: {
        tone: "danger",
        text: "This month's sandbox minutes are used: new runs, scheduled ones too, are refused until the month ends.",
      },
    };
  }
  if (used >= quota * 0.8) {
    return {
      text,
      notice: { tone: "warning", text: "Your tools have used most of this month's sandbox minutes." },
    };
  }
  return { text, notice: null };
}
