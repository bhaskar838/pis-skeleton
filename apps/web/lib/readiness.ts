/**
 * D-09 data readiness report, basic (SPEC §9 D-09, ADR-0070): the Data Readiness Profile v1 (`contracts/drp.v1.json`)
 * read for a person: each domain's readiness, history depth and completeness, and what to connect to improve it.
 * The profile holds counts, shares, dates and codes only. Everything here is computed from it, deterministically.
 */
import { CBM_ENTITIES, CBM_ENTITY_NAMES, type CbmDomain, type CbmEntityName } from "@dcs/cbm";

import type { Tone } from "./mapping";

export type Readiness = "READY" | "PARTIAL" | "MISSING";

export interface History {
  field: string;
  first: string;
  last: string;
  months: number;
  gap_months: number;
}

export interface PresentEntity {
  present: true;
  rows: number;
  parties?: number;
  history: History | null;
  completeness: Record<string, number>;
  base_amounts?: number;
  dq_score: number | null;
  freshness_hours: number | null;
  sources: string[];
}

export type EntityProfile = PresentEntity | { present: false };

export interface Drp {
  drp_version: "1.0";
  tenant_id: string;
  generated_at: string;
  tps_version: string;
  cbm_version: string;
  business_signals: {
    revenue_model: ("subscription" | "transactional" | "project")[];
    b2c_ratio: number | null;
    locations: number;
    currencies: string[];
    channels: string[];
  };
  entities: Record<string, EntityProfile>;
  domains: Record<CbmDomain, Readiness>;
}

export const DOMAINS: readonly CbmDomain[] = [
  "party",
  "sales",
  "commerce",
  "finance",
  "marketing",
  "web",
  "support",
  "people",
  "operations",
  "communication",
  "generic",
];

export const DOMAIN_LABEL: Record<CbmDomain, string> = {
  party: "Customers and contacts",
  sales: "Sales",
  commerce: "Commerce",
  finance: "Finance",
  marketing: "Marketing",
  web: "Web and product",
  support: "Support",
  people: "People",
  operations: "Operations",
  communication: "Communication",
  generic: "Other records",
};

/** What usually fills a domain: the "connect X" of "connect X to improve Y". */
const DOMAIN_SOURCES: Record<CbmDomain, string> = {
  party: "a customer list or your CRM's contacts",
  sales: "your CRM's leads and opportunities",
  commerce: "orders from your store, POS or marketplace",
  finance: "invoices and payments from your accounting software",
  marketing: "your ad accounts or email campaigns",
  web: "your web analytics",
  support: "your helpdesk's tickets",
  people: "an employee list or payroll export",
  operations: "inventory, purchase orders or bookings",
  communication: "your messaging or chat exports",
  generic: "any other business records",
};

export const READINESS_LABEL: Record<Readiness, string> = { READY: "Ready", PARTIAL: "Partial", MISSING: "Missing" };
export const READINESS_TONE: Record<Readiness, Tone> = { READY: "success", PARTIAL: "warning", MISSING: "neutral" };

/** The share of a domain's needed fields a READY domain fills on average (DRP v1's rule). */
export const READY_COMPLETENESS = 0.8;

export function present(profile: EntityProfile | undefined): profile is PresentEntity {
  return profile?.present === true;
}

/** The average share of an entity's commonly needed fields that have a value; null when it lists none. */
export function completeness(profile: PresentEntity): number | null {
  const shares = Object.values(profile.completeness);
  return shares.length ? shares.reduce((a, b) => a + b, 0) / shares.length : null;
}

export function percent(share: number | null | undefined): string {
  return share === null || share === undefined ? "—" : `${Math.round(share * 100)} %`;
}

export function monthsText(months: number): string {
  if (months < 12) return `${months} ${months === 1 ? "month" : "months"}`;
  const years = Math.floor(months / 12);
  const rest = months % 12;
  return `${years} ${years === 1 ? "year" : "years"}${rest ? ` ${rest} ${rest === 1 ? "month" : "months"}` : ""}`;
}

export function historyText(history: History | null): string {
  if (!history) return "—";
  const gaps = history.gap_months ? `, ${history.gap_months} without rows` : "";
  return `${monthsText(history.months)} (${history.first} to ${history.last}${gaps})`;
}

export interface EntityRow {
  name: CbmEntityName;
  label: string;
  kind: "dimension" | "fact";
  profile: PresentEntity;
  completeness: number | null;
}

export interface DomainRow {
  domain: CbmDomain;
  label: string;
  readiness: Readiness;
  entities: EntityRow[];
  total: number;
  rows: number;
  /** The longest history among the domain's facts (else its dimensions). */
  history: History | null;
  completeness: number | null;
}

function longest(histories: (History | null)[]): History | null {
  return histories.reduce<History | null>((best, h) => (h && (!best || h.months > best.months) ? h : best), null);
}

/** Each domain with the entities that have rows, in the model's order. */
export function domainRows(drp: Drp): DomainRow[] {
  return DOMAINS.map((domain) => {
    const names = CBM_ENTITY_NAMES.filter((n) => CBM_ENTITIES[n].domain === domain);
    const entities: EntityRow[] = [];
    for (const name of names) {
      const profile = drp.entities[name];
      if (!present(profile)) continue;
      const info = CBM_ENTITIES[name];
      entities.push({ name, label: info.label, kind: info.kind, profile, completeness: completeness(profile) });
    }
    const facts = entities.filter((e) => e.kind === "fact");
    const filled = entities.map((e) => e.completeness).filter((c): c is number => c !== null);
    return {
      domain,
      label: DOMAIN_LABEL[domain],
      readiness: drp.domains[domain] ?? "MISSING",
      entities,
      total: names.length,
      rows: entities.reduce((sum, e) => sum + e.profile.rows, 0),
      history: longest((facts.length ? facts : entities).map((e) => e.profile.history)),
      completeness: filled.length ? filled.reduce((a, b) => a + b, 0) / filled.length : null,
    };
  });
}

export interface Suggestion {
  domain: CbmDomain;
  text: string;
}


/**
 * "Connect X to improve Y": a missing domain names what usually fills it; a partial one names what keeps it from
 * READY (no fact with rows yet, or the entities whose needed fields are filled least, with up to three such fields).
 */
export function suggestions(rows: readonly DomainRow[]): Suggestion[] {
  const out: Suggestion[] = [];
  for (const row of rows) {
    if (row.readiness === "READY") continue;
    if (row.readiness === "MISSING") {
      if (row.domain === "generic") continue; // nothing to ask for: custom records are optional
      out.push({ domain: row.domain, text: `Connect ${DOMAIN_SOURCES[row.domain]} to add ${row.label.toLowerCase()}.` });
      continue;
    }
    const hasFacts = CBM_ENTITY_NAMES.some((n) => CBM_ENTITIES[n].domain === row.domain && CBM_ENTITIES[n].kind === "fact");
    if (hasFacts && !row.entities.some((e) => e.kind === "fact")) {
      out.push({ domain: row.domain, text: `Connect ${DOMAIN_SOURCES[row.domain]}: ${row.label.toLowerCase()} has lists but no records of activity yet.` });
    }
    const thin = row.entities
      .filter((e) => e.completeness !== null && e.completeness < READY_COMPLETENESS)
      .sort((a, b) => (a.completeness ?? 0) - (b.completeness ?? 0));
    for (const e of thin) {
      const missing = Object.entries(e.profile.completeness)
        .filter(([, share]) => share < READY_COMPLETENESS)
        .sort(([, a], [, b]) => a - b)
        .slice(0, 3)
        .map(([field]) => field.replaceAll("_", " "));
      out.push({
        domain: row.domain,
        text: `${e.label}: ${percent(e.completeness)} of the commonly needed fields are filled. Map or add ${missing.join(", ")} to improve ${row.label.toLowerCase()}.`,
      });
    }
  }
  return out;
}

export function isDrp(value: unknown): value is Drp {
  if (typeof value !== "object" || value === null) return false;
  const doc = value as Partial<Drp>;
  return doc.drp_version === "1.0" && typeof doc.entities === "object" && typeof doc.domains === "object" && !!doc.business_signals;
}
