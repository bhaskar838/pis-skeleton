import type { CoreColumn } from "@dcs/api-client";
import { describe, expect, it } from "vitest";

import {
  columnLabel,
  composeFilter,
  displayValue,
  filtersFrom,
  filterText,
  humanize,
  listColumns,
  MAX_FILTERS,
  modelHref,
  opLabel,
  parseFilter,
  recordTitle,
  valueInput,
} from "./model";

function column(name: string, type: string, extra: Partial<CoreColumn> = {}): CoreColumn {
  return { name, field: name, type, description: `${name} described`, pii: "none", derived: false, values: [], filters: ["eq"], ...extra };
}

const ASHA = "0b6f3c1e-2a4d-4e5f-8a9b-0c1d2e3f4a5b";
const COLUMNS = [
  column("person_id", "ref", { ref: "person" }),
  column("member_code", "text"),
  column("status", "enum", { values: ["active", "on_hold"] }),
  column("fee_minor", "money"),
  column("fee_base_minor", "money", { derived: true, field: "fee_minor" }),
  column("currency", "currency"),
  column("start_date", "date"),
  column("auto_renew", "bool"),
  column("sessions_used", "integer"),
];

describe("labels", () => {
  it("names columns as a person reads them", () => {
    expect(columnLabel({ name: "date_of_birth", derived: false })).toBe("Date of birth");
    expect(columnLabel({ name: "fee_minor", derived: false })).toBe("Fee");
    expect(columnLabel({ name: "phone_e164", derived: false })).toBe("Phone");
    expect(columnLabel({ name: "person_id", derived: false })).toBe("Person");
    expect(columnLabel({ name: "fee_base_minor", derived: true })).toBe("Fee (base currency)");
    expect(columnLabel({ name: "fx_rate_to_base", derived: true })).toBe("Rate to base currency");
    expect(columnLabel({ name: "secret_value_hint", derived: true })).toBe("Value (last characters)");
    expect(humanize("on_hold")).toBe("On hold");
    expect(humanize("")).toBe("");
  });

  it("names operators by the column's type", () => {
    expect(opLabel("lt", "date")).toBe("before");
    expect(opLabel("ge", "timestamp")).toBe("at or after");
    expect(opLabel("gt", "money")).toBe("more than");
    expect(opLabel("not_null", "text")).toBe("is not empty");
    expect(opLabel("unknown", "text")).toBe("unknown");
  });
});

describe("values", () => {
  const values = {
    person_id: ASHA,
    member_code: "M001",
    status: "on_hold",
    fee_minor: 250000,
    fee_base_minor: 250000,
    currency: "INR",
    start_date: "2026-01-05",
    auto_renew: false,
    sessions_used: 1200,
  };
  const shown = (name: string, v: Record<string, unknown> = values) => {
    const c = COLUMNS.find((x) => x.name === name);
    if (!c) throw new Error(name);
    return displayValue(c, v);
  };

  it("formats each type", () => {
    expect(shown("fee_minor").text).toBe("₹2,500.00");
    expect(shown("fee_base_minor").text).toBe("250,000"); // the organisation's base currency: a plain number
    expect(shown("status").text).toBe("On hold");
    expect(shown("start_date").text).toBe("5 Jan 2026");
    expect(shown("auto_renew").text).toBe("No");
    expect(shown("sessions_used").text).toBe("1,200");
    expect(shown("member_code").text).toBe("M001");
  });

  it("links a ref to the record it points at", () => {
    expect(shown("person_id")).toEqual({ text: "0b6f3c1e", href: `/studio/model/person/${ASHA}` });
    expect(shown("person_id", { person_id: "not-an-id" })).toEqual({ text: "not-an-id" });
  });

  it("shows empty values as a dash, and money without a usable currency as a number", () => {
    expect(shown("member_code", {})).toEqual({ text: "—", muted: true });
    expect(shown("fee_minor", { fee_minor: 250000, currency: null }).text).toBe("250,000");
    expect(shown("fee_minor", { fee_minor: 250000, currency: "ZZZ" }).text).toMatch(/^ZZZ\s2,500\.00$/);
    expect(shown("fee_minor", { fee_minor: "250000", currency: "INR" }).text).toBe("250000");
    expect(displayValue(column("extra", "text"), { extra: { a: 1 } }).text).toBe('{"a":1}');
  });

  it("titles a record by its first text value", () => {
    expect(recordTitle(ASHA, values, COLUMNS)).toBe("M001");
    expect(recordTitle(ASHA, { member_code: "  " }, COLUMNS)).toBe("Record 0b6f3c1e");
  });

  it("lists the business columns that have a value on the page", () => {
    const rows = [{ member_code: "M1", fee_minor: 1, fee_base_minor: 1 }, { status: "active" }];
    expect(listColumns(COLUMNS, rows).map((c) => c.name)).toEqual(["member_code", "status", "fee_minor"]);
    expect(listColumns(COLUMNS, rows, 1).map((c) => c.name)).toEqual(["member_code"]);
  });
});

describe("filters", () => {
  it("compose and parse the API's field:operator:value", () => {
    expect(composeFilter("status", "eq", "active")).toBe("status:eq:active");
    expect(composeFilter("email", "null", "ignored")).toBe("email:null");
    expect(parseFilter("note:contains:a:b")).toEqual({ raw: "note:contains:a:b", field: "note", op: "contains", value: "a:b" });
    expect(parseFilter("email:null").value).toBeNull();
  });

  it("read as a sentence", () => {
    expect(filterText("status:eq:on_hold", COLUMNS)).toBe("Status is On hold");
    expect(filterText("auto_renew:eq:true", COLUMNS)).toBe("Auto renew is yes");
    expect(filterText("start_date:lt:2026-01-01", COLUMNS)).toBe("Start date before 2026-01-01");
    expect(filterText("member_code:null", COLUMNS)).toBe("Member code is empty");
    expect(filterText("mystery_field:eq:x", COLUMNS)).toBe("Mystery field is x");
  });

  it("come from the address, malformed ones dropped", () => {
    expect(filtersFrom(undefined)).toEqual([]);
    expect(filtersFrom("status:eq:active")).toEqual(["status:eq:active"]);
    expect(filtersFrom(["", "nocolon", "x".repeat(301), "a:null"])).toEqual(["a:null"]);
    expect(filtersFrom(Array.from({ length: 12 }, (_, i) => `f${i}:null`))).toHaveLength(MAX_FILTERS);
  });

  it("go back into the address with the other options", () => {
    expect(modelHref("person", [])).toBe("/studio/model/person");
    expect(modelHref("person", ["full_name:contains:a&b", "email:null"], { deleted: true, cursor: ASHA })).toBe(
      `/studio/model/person?filter=full_name%3Acontains%3Aa%26b&filter=email%3Anull&deleted=1&cursor=${ASHA}`,
    );
  });

  it("ask for a value the way the type needs", () => {
    expect(valueInput("enum").kind).toBe("select");
    expect(valueInput("bool").kind).toBe("select");
    expect(valueInput("date").inputType).toBe("date");
    expect(valueInput("timestamp")).toEqual({ kind: "input", inputType: "datetime-local", hint: "UTC" });
    expect(valueInput("money").hint).toContain("minor units");
    expect(valueInput("decimal").inputType).toBe("number");
    expect(valueInput("text").inputType).toBe("text");
  });
});
