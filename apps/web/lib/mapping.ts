/**
 * The Mapping Workbench's model of a Mapping Spec (D-03; ADR-0071, ADR-0072): what a person edits, the links from
 * dataset columns to CBM fields, and the labels the page shows. Pure functions only: the page and its client
 * components share them, and the tests pin them.
 *
 * A spec holds column names, CBM field names and DSL expressions, never a cell value (ADR-0062).
 */

/** The parts of a Mapping Spec a person writes (`dcs_contracts.mapping_spec.EDITABLE`, control-api's EditableSpec). */
export interface FieldSpec {
  expr: string;
  confidence?: number;
  decided_by?: string;
}

export interface EditableSpec {
  target_entity: string;
  also_creates?: string[];
  row_filters?: { exclude: string }[];
  unpivot?: { columns: string[]; name: string; value: string };
  lookups?: Record<string, { dataset_id: string }>;
  source_pk: string;
  fields: Record<string, FieldSpec>;
  child_mappings?: Record<string, { fields: Record<string, FieldSpec> }>;
}

export const EDITABLE = [
  "target_entity",
  "also_creates",
  "row_filters",
  "unpivot",
  "lookups",
  "source_pk",
  "fields",
  "child_mappings",
] as const;

export type VersionStatus = "DRAFT" | "AUTO_ACCEPTED" | "ACCEPTED" | "REJECTED" | "SUPERSEDED";

/** The key of the source key's row in the field list. */
export const SOURCE_KEY = "source_pk";

/** One editable expression of the spec: the source key, a target field or a child's field. */
export interface FieldRow {
  /** `source_pk`, `<field>` or `<child>.<field>` (a child entity's name never holds a dot). */
  path: string;
  entity: string;
  field: string;
  expr: string;
  confidence: number | null;
  decidedBy: string | null;
}

/** The editable part of a stored spec document: everything else (version, status, provenance) is the worker's. */
export function editable(doc: Record<string, unknown>): EditableSpec {
  const out: Record<string, unknown> = {};
  for (const key of EDITABLE) {
    if (doc[key] !== undefined && doc[key] !== null) out[key] = structuredClone(doc[key]);
  }
  return {
    ...(out as Partial<EditableSpec>),
    target_entity: typeof doc.target_entity === "string" ? doc.target_entity : "",
    source_pk: typeof doc.source_pk === "string" ? doc.source_pk : "",
    fields: (out.fields as EditableSpec["fields"] | undefined) ?? {},
  };
}

/** Every expression a person may edit, the source key first, then the target's fields, then each child's. */
export function fieldRows(spec: EditableSpec): FieldRow[] {
  const rows: FieldRow[] = [
    { path: SOURCE_KEY, entity: spec.target_entity, field: SOURCE_KEY, expr: spec.source_pk, confidence: null, decidedBy: null },
  ];
  const add = (entity: string, prefix: string, fields: Record<string, FieldSpec>) => {
    for (const [field, f] of Object.entries(fields)) {
      rows.push({
        path: `${prefix}${field}`,
        entity,
        field,
        expr: f.expr,
        confidence: typeof f.confidence === "number" ? f.confidence : null,
        decidedBy: f.decided_by ?? null,
      });
    }
  };
  add(spec.target_entity, "", spec.fields);
  for (const [child, mapping] of Object.entries(spec.child_mappings ?? {})) add(child, `${child}.`, mapping.fields);
  return rows;
}

function splitPath(path: string): { child: string | null; field: string } {
  if (path.startsWith("attributes.")) return { child: null, field: path };
  const dot = path.indexOf(".");
  if (dot < 0) return { child: null, field: path };
  return { child: path.slice(0, dot), field: path.slice(dot + 1) };
}

/** The spec with one expression changed, or added: the person wrote it, so the model's confidence goes. */
export function withExpr(spec: EditableSpec, path: string, expr: string): EditableSpec {
  if (path === SOURCE_KEY) return { ...spec, source_pk: expr };
  const { child, field } = splitPath(path);
  if (child === null) return { ...spec, fields: { ...spec.fields, [field]: { expr } } };
  const children = { ...(spec.child_mappings ?? {}) };
  children[child] = { fields: { ...(children[child]?.fields ?? {}), [field]: { expr } } };
  return { ...spec, child_mappings: children };
}

function omit<T>(record: Record<string, T>, key: string): Record<string, T> {
  return Object.fromEntries(Object.entries(record).filter(([k]) => k !== key));
}

/** The spec without one field (the source key cannot be removed; a child left without fields goes too). */
export function withoutField(spec: EditableSpec, path: string): EditableSpec {
  if (path === SOURCE_KEY) return spec;
  const { child, field } = splitPath(path);
  if (child === null) return { ...spec, fields: omit(spec.fields, field) };
  const fields = omit(spec.child_mappings?.[child]?.fields ?? {}, field);
  if (Object.keys(fields).length > 0) {
    return { ...spec, child_mappings: { ...(spec.child_mappings ?? {}), [child]: { fields } } };
  }
  const { child_mappings, also_creates, ...rest } = spec;
  const children = omit(child_mappings ?? {}, child);
  const also = (also_creates ?? []).filter((e) => e !== child);
  return {
    ...rest,
    ...(Object.keys(children).length ? { child_mappings: children } : {}),
    ...(also.length ? { also_creates: also } : {}),
  };
}

const COLUMN_REF = /\bcol\(\s*"((?:[^"\\]|\\.)*)"\s*\)/g;

/** The dataset columns an expression reads with `col("…")`, in order, each once. */
export function columnRefs(expr: string): string[] {
  const seen: string[] = [];
  for (const m of expr.matchAll(COLUMN_REF)) {
    const name = (m[1] ?? "").replace(/\\(.)/g, "$1");
    if (!seen.includes(name)) seen.push(name);
  }
  return seen;
}

/** A DSL string literal for a column name (as the compiler reads them: backslash escapes). */
export function columnExpr(column: string): string {
  return `col("${column.replace(/\\/g, "\\\\").replace(/"/g, '\\"')}")`;
}

export interface Link {
  column: string;
  path: string;
}

/** Column → field links for the canvas: one per column a field's expression reads, known columns only. */
export function links(spec: EditableSpec, columns: readonly string[]): Link[] {
  const known = new Set(columns);
  const out: Link[] = [];
  for (const row of fieldRows(spec)) {
    for (const column of columnRefs(row.expr)) if (known.has(column)) out.push({ column, path: row.path });
  }
  return out;
}

/** Columns no expression reads: candidates the person may still map. */
export function unusedColumns(spec: EditableSpec, columns: readonly string[]): string[] {
  const used = new Set(links(spec, columns).map((l) => l.column));
  return columns.filter((c) => !used.has(c));
}

export type Tone = "success" | "warning" | "danger" | "neutral";

/** Confidence chips: a field the model or the rules were sure of, unsure of, or that a person wrote (none). */
export function confidenceTone(confidence: number | null): Tone {
  if (confidence === null) return "neutral";
  if (confidence >= 0.9) return "success";
  if (confidence >= 0.7) return "warning";
  return "danger";
}

export function confidenceText(confidence: number | null): string {
  return confidence === null ? "set by hand" : `${Math.round(confidence * 100)} %`;
}

/** Who proposed a version or decided a field, in words (`llm:…`, `rules:…`, `template:…`, `user:<id>`). */
export function actorLabel(actor: string | null | undefined): string {
  if (!actor) return "";
  if (actor.startsWith("user:")) return "a person";
  if (actor.startsWith("llm:")) return "the model";
  if (actor.startsWith("template:")) return `template ${actor.slice("template:".length).split("@")[0]}`;
  if (actor.startsWith("rules:")) return "the rules";
  if (actor.startsWith("memory:")) return "Mapping Memory";
  return actor;
}

export const STATUS_LABEL: Record<VersionStatus, string> = {
  DRAFT: "Draft",
  AUTO_ACCEPTED: "Accepted automatically",
  ACCEPTED: "Accepted",
  REJECTED: "Rejected",
  SUPERSEDED: "Replaced",
};

export const STATUS_TONE: Record<VersionStatus, Tone> = {
  DRAFT: "warning",
  AUTO_ACCEPTED: "success",
  ACCEPTED: "success",
  REJECTED: "danger",
  SUPERSEDED: "neutral",
};

/** A person may accept a draft or an auto-accepted version, and reject a draft (ADR-0063). */
export function decisions(status: VersionStatus): { accept: boolean; reject: boolean } {
  return { accept: status === "DRAFT" || status === "AUTO_ACCEPTED", reject: status === "DRAFT" };
}

/** Whether the person changed anything since the version they started from. */
export function changed(a: EditableSpec, b: EditableSpec): boolean {
  return canonical(a) !== canonical(b);
}

function canonical(value: unknown): string {
  return JSON.stringify(value, (_k, v: unknown) =>
    v && typeof v === "object" && !Array.isArray(v)
      ? Object.fromEntries(Object.entries(v as Record<string, unknown>).sort(([x], [y]) => x.localeCompare(y)))
      : v,
  );
}

/** The dry run's failed assertions, as the summary keeps them (ADR-0062): `<name>: <reason>`. */
export function failedAssertions(summary: Record<string, unknown> | null | undefined): string[] {
  const list = Array.isArray(summary?.assertions) ? (summary.assertions as unknown[]) : [];
  const out: string[] = [];
  for (const a of list) {
    if (!a || typeof a !== "object") continue;
    const { name, passed, reasons } = a as { name?: unknown; passed?: unknown; reasons?: unknown };
    if (passed === true || typeof name !== "string") continue;
    for (const r of Array.isArray(reasons) ? reasons : []) if (typeof r === "string") out.push(`${name}: ${r}`);
  }
  return out;
}

/** The address of a dataset's Workbench, at a version when one is chosen. */
export function workbenchHref(datasetId: string, version?: number): string {
  return `/studio/mapping/${datasetId}${version ? `?version=${version}` : ""}`;
}

/** The newest version of each dataset's mapping, from versions listed newest first; drafts waiting first. */
export function latestPerDataset<T extends { dataset_id: string; status: string }>(items: readonly T[]): T[] {
  const seen = new Set<string>();
  const out = items.filter((v) => (seen.has(v.dataset_id) ? false : (seen.add(v.dataset_id), true)));
  return out.sort((a, b) => Number(b.status === "DRAFT") - Number(a.status === "DRAFT"));
}
