/**
 * T-04 my tools (SPEC §9.2 T-04; P3-T9c2, ADR-0098, ADR-0099): the toolkit's schedules in words, and the run form
 * drawn from a tool's `params_schema`. The form only helps: the runs route checks the parameters against the schema
 * (ADR-0089) and its refusal is shown as it words it. A schema's titles and descriptions are the tool's words: text.
 */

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

export function scheduleLine(cron: string | null | undefined): string {
  return cron
    ? `${cronText(cron)}, once scheduled runs are switched on. Until then, start its runs here.`
    : "Runs only when someone starts it.";
}
