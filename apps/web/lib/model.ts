/**
 * D-07 Model explorer helpers (P2-T13a): labels, values and filters for the business model in core. The API says which
 * columns an entity has and which filter operators each accepts (GET /v1/core); these helpers only present them.
 */
import type { CoreColumn } from "@dcs/api-client";
import { formatDateTime, formatMoneyMinor, formatNumber } from "@dcs/ui";

export const ENTITY_NAME = /^[a-z][a-z0-9_]{0,39}$/;
export const RECORD_ID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
export const MAX_FILTERS = 10;
const MAX_FILTER_LENGTH = 300;

/** "date_of_birth" → "Date of birth"; "fee_minor" → "Fee"; "phone_e164" → "Phone"; derived columns say what they are. */
export function columnLabel(column: Pick<CoreColumn, "name" | "derived">): string {
  const { name } = column;
  if (name === "fx_rate_to_base") return "Rate to base currency";
  if (name.endsWith("_base_minor")) return `${humanize(name.slice(0, -"_base_minor".length))} (base currency)`;
  if (name.endsWith("_hint")) return `${humanize(name.slice(0, -"_hint".length).replace(/^secret_/, ""))} (last characters)`;
  return humanize(name.replace(/_minor$/, "").replace(/_e164$/, "").replace(/_id$/, ""));
}

export function humanize(name: string): string {
  const words = name.replace(/_/g, " ").trim();
  return words ? words.charAt(0).toUpperCase() + words.slice(1) : name;
}

export function shortId(id: string): string {
  return id.slice(0, 8);
}

export interface DisplayValue {
  text: string;
  href?: string;
  muted?: boolean;
}

const EMPTY: DisplayValue = { text: "—", muted: true };

function formatDate(iso: string): string {
  const day = new Date(`${iso}T00:00:00Z`);
  if (Number.isNaN(day.getTime())) return iso;
  return new Intl.DateTimeFormat("en-GB", { dateStyle: "medium", timeZone: "UTC" }).format(day);
}

/** A record's value as shown: money in its row's currency, refs as links to the record they point at. */
export function displayValue(column: CoreColumn, values: Record<string, unknown>): DisplayValue {
  const value = values[column.name];
  if (value === null || value === undefined || value === "") return EMPTY;
  switch (column.type) {
    case "money": {
      if (typeof value !== "number") return { text: String(value) };
      const currency = values.currency;
      if (column.derived || typeof currency !== "string" || !/^[A-Z]{3}$/.test(currency)) return { text: formatNumber(value) };
      try {
        return { text: formatMoneyMinor(value, currency, { currency }) };
      } catch {
        return { text: `${formatNumber(value)} ${currency}` };
      }
    }
    case "integer":
      return { text: typeof value === "number" ? formatNumber(value) : String(value) };
    case "bool":
      return { text: value === true ? "Yes" : value === false ? "No" : String(value) };
    case "enum":
      return { text: humanize(String(value)) };
    case "date":
      return { text: formatDate(String(value)) };
    case "timestamp":
      return { text: formatDateTime(String(value)) };
    case "ref": {
      const id = String(value);
      return column.ref && RECORD_ID.test(id) && ENTITY_NAME.test(column.ref)
        ? { text: shortId(id), href: `/studio/model/${column.ref}/${id}` }
        : { text: id };
    }
    default:
      return { text: typeof value === "object" ? JSON.stringify(value) : String(value) };
  }
}

/** What to call a record: its first text value (a name, a code), else the start of its ID. */
export function recordTitle(id: string, values: Record<string, unknown>, columns: CoreColumn[]): string {
  for (const c of columns) {
    if (c.derived || c.type !== "text") continue;
    const v = values[c.name];
    if (typeof v === "string" && v.trim()) return v.trim();
  }
  return `Record ${shortId(id)}`;
}

/** The columns a page of records shows: business columns with a value in at least one row, at most `max`. */
export function listColumns(columns: CoreColumn[], rows: Record<string, unknown>[], max = 7): CoreColumn[] {
  return columns
    .filter((c) => !c.derived && rows.some((r) => r[c.name] !== null && r[c.name] !== undefined && r[c.name] !== ""))
    .slice(0, max);
}

// ------------------------------------------------------------------------------------------------ filters
const ORDER_WORDS: Record<string, [string, string, string, string]> = {
  date: ["before", "on or before", "after", "on or after"],
  timestamp: ["before", "at or before", "after", "at or after"],
};
const NUMBER_WORDS: [string, string, string, string] = ["less than", "at most", "more than", "at least"];

export function opLabel(op: string, type: string): string {
  const [lt, le, gt, ge] = ORDER_WORDS[type] ?? NUMBER_WORDS;
  const words: Record<string, string> = {
    eq: "is",
    ne: "is not",
    contains: "contains",
    lt,
    le,
    gt,
    ge,
    null: "is empty",
    not_null: "is not empty",
  };
  return words[op] ?? op;
}

export function takesValue(op: string): boolean {
  return op !== "null" && op !== "not_null";
}

export function composeFilter(field: string, op: string, value = ""): string {
  return takesValue(op) ? `${field}:${op}:${value}` : `${field}:${op}`;
}

export interface ParsedFilter {
  raw: string;
  field: string;
  op: string;
  value: string | null;
}

export function parseFilter(raw: string): ParsedFilter {
  const [field = "", op = "", ...rest] = raw.split(":");
  return { raw, field, op, value: rest.length ? rest.join(":") : null };
}

/** "Gender is female", "Fee at least 200000", "Email is empty": a filter as a person reads it. */
export function filterText(raw: string, columns: CoreColumn[]): string {
  const f = parseFilter(raw);
  const column = columns.find((c) => c.name === f.field);
  const label = column ? columnLabel(column) : humanize(f.field);
  const op = opLabel(f.op, column?.type ?? "text");
  if (f.value === null) return `${label} ${op}`;
  const value = column?.type === "enum" ? humanize(f.value) : column?.type === "bool" ? (f.value === "true" ? "yes" : "no") : f.value;
  return `${label} ${op} ${value}`;
}

/** Filters from the page's address, as the API takes them; anything malformed is dropped (the API checks the rest). */
export function filtersFrom(param: string | string[] | undefined): string[] {
  const list = param === undefined ? [] : Array.isArray(param) ? param : [param];
  return list.filter((f) => f.length > 0 && f.length <= MAX_FILTER_LENGTH && f.includes(":")).slice(0, MAX_FILTERS);
}

/** A page's address with these filters, whether deleted records are included, and a cursor. */
export function modelHref(entity: string, filters: string[], options: { deleted?: boolean; cursor?: string | null } = {}): string {
  const qs = new URLSearchParams();
  for (const f of filters) qs.append("filter", f);
  if (options.deleted) qs.set("deleted", "1");
  if (options.cursor) qs.set("cursor", options.cursor);
  const query = qs.toString();
  return `/studio/model/${entity}${query ? `?${query}` : ""}`;
}

/** How the filter bar asks for a value of this column type. */
export function valueInput(type: string): { kind: "select" | "input"; inputType?: string; hint?: string } {
  switch (type) {
    case "enum":
    case "bool":
      return { kind: "select" };
    case "date":
      return { kind: "input", inputType: "date" };
    case "timestamp":
      return { kind: "input", inputType: "datetime-local", hint: "UTC" };
    case "money":
      return { kind: "input", inputType: "number", hint: "in minor units: 2500.00 is 250000" };
    case "integer":
    case "decimal":
      return { kind: "input", inputType: "number" };
    default:
      return { kind: "input", inputType: "text" };
  }
}
