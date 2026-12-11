// A Data Readiness Profile v1 for the readiness tests (lib and component): three domains with data.
import type { Drp, PresentEntity } from "@/lib/readiness";

export function entity(rows: number, completeness: Record<string, number>, history: PresentEntity["history"] = null): PresentEntity {
  return { present: true, rows, history, completeness, dq_score: null, freshness_hours: 5, sources: ["src_1"] };
}

export const DRP: Drp = {
  drp_version: "1.0",
  tenant_id: "t_abcdefghij",
  generated_at: "2026-12-11T09:00:00Z",
  tps_version: "1.0.2",
  cbm_version: "0.12",
  business_signals: { revenue_model: ["subscription"], b2c_ratio: 0.75, locations: 2, currencies: ["INR"], channels: [] },
  entities: {
    party: entity(120, { name: 1, type: 0.9 }),
    person: entity(118, { full_name: 1, email: 0.4, phone: 0.2 }),
    membership: entity(130, { plan_name: 1, fee_minor: 0.98 }, { field: "start_date", first: "2024-01-01", last: "2026-11-30", months: 35, gap_months: 2 }),
    order: { present: false },
    invoice: entity(40, { number: 1, total_minor: 0.5, issued_at: 0.3, status: 0.2 }, { field: "issued_at", first: "2026-06-01", last: "2026-11-01", months: 6, gap_months: 0 }),
  },
  domains: {
    party: "PARTIAL",
    sales: "MISSING",
    commerce: "MISSING",
    finance: "PARTIAL",
    marketing: "MISSING",
    web: "MISSING",
    support: "MISSING",
    people: "MISSING",
    operations: "PARTIAL",
    communication: "MISSING",
    generic: "MISSING",
  },
};
