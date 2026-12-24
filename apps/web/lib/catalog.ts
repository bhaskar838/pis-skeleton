/**
 * S-02's connector catalog (P4-T9c, ADR-0144): the search and category as the page's address holds them, the API query
 * they make, the words for each category and coverage, and what each system offers (connect its API, read its database,
 * read it through DCS Bridge, or upload its exports). The API checks every filter again and decides what is listed.
 */
import type { CatalogEntrySummary } from "@dcs/api-client";

export const Q_MAX = 100;
export const LIMIT = 100;
export const NAME_MAX = 120;

/** The catalog's categories (catalog/schema.json), in words. */
export const CATEGORIES: Record<string, string> = {
  crm: "CRM",
  accounting: "Accounting",
  erp: "ERP",
  payments: "Payments",
  ecommerce: "E-commerce",
  marketplace: "Marketplaces",
  advertising: "Advertising",
  analytics: "Analytics",
  marketing: "Marketing",
  email: "E-mail",
  messaging: "Messaging",
  support: "Support",
  hr: "HR",
  payroll: "Payroll",
  project_management: "Project management",
  productivity: "Productivity",
  storage: "Files and storage",
  communication: "Communication",
  telephony: "Telephony",
  pos: "Point of sale",
  hospitality: "Hospitality",
  retail: "Retail",
  vertical_saas: "Industry software",
  fitness: "Fitness",
  clinic: "Clinics",
  logistics: "Logistics",
  banking: "Banking",
  data_warehouse: "Data warehouses",
  database: "Databases",
};

export type Coverage = CatalogEntrySummary["coverage"];

/** What a system's API reaches, in words a person reads (SPEC §5.3's definitions). */
export const COVERAGE: Record<
  Coverage,
  { label: string; tone: "success" | "primary" | "warning" | "neutral" }
> = {
  FULL: { label: "Full API", tone: "success" },
  PARTIAL: { label: "Partial API", tone: "primary" },
  EVENTS_ONLY: { label: "Events only", tone: "warning" },
  EXPORT_ONLY: { label: "Exports only", tone: "warning" },
  NONE: { label: "No API", tone: "neutral" },
};

export interface CatalogFilter {
  q: string | null;
  category: string | null;
}

type Params = Record<string, string | string[] | undefined>;

function one(params: Params, name: string): string | undefined {
  const v = params[name];
  return Array.isArray(v) ? v[0] : v;
}

/** The filter in the page's address; anything it cannot read is left out, never guessed at. */
export function readFilter(params: Params): CatalogFilter {
  const q = (one(params, "q") ?? "").trim().slice(0, Q_MAX);
  const category = one(params, "category") ?? "";
  return { q: q || null, category: category in CATEGORIES ? category : null };
}

/** The control-api query for the filter. */
export function catalogQuery(filter: CatalogFilter): string {
  const out = new URLSearchParams({ limit: String(LIMIT) });
  if (filter.q) out.set("q", filter.q);
  if (filter.category) out.set("category", filter.category);
  return `/v1/catalog?${out.toString()}`;
}

export interface Offer {
  kind: "connect" | "database" | "bridge" | "files";
  href: string;
  label: string;
}

/** What a person can do with a system: connect DCS's connector for it, read the database it keeps its data in, read it
 * on its own computer, or upload its exports. The best this deployment has comes first (SPEC §5.2's order). */
export function offerFor(entry: Pick<CatalogEntrySummary, "connector" | "coverage" | "database" | "bridge">): Offer {
  if (entry.connector && (entry.coverage === "FULL" || entry.coverage === "PARTIAL")) {
    return { kind: "connect", href: `/sources/new/api/${entry.connector}`, label: "Connect" };
  }
  if (entry.database) {
    return { kind: "database", href: `/sources/new/database/${entry.database}`, label: "Connect the database" };
  }
  if (entry.bridge) return { kind: "bridge", href: "/sources/bridge", label: "Read it with DCS Bridge" };
  return { kind: "files", href: "/sources/upload", label: "Upload its exports" };
}

/** A category's words; an unknown one is spelt out from its ID. */
export function categoryLabel(id: string): string {
  return CATEGORIES[id] ?? id.replaceAll("_", " ");
}

/** The request's name as the API takes it, or why not. */
export function requestName(raw: string): { ok: true; name: string } | { ok: false; error: string } {
  const name = raw.trim();
  if (!name) return { ok: false, error: "Name the system you use." };
  if (name.length > NAME_MAX) return { ok: false, error: `Use at most ${NAME_MAX} characters.` };
  if (!/[\p{L}\p{N}]/u.test(name)) return { ok: false, error: "Name the system with letters or digits." };
  return { ok: true, name };
}
