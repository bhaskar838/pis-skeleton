import type { Schemas } from "@dcs/api-client";
import { render, screen, within } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import { byDomain, CbmModel, EntityFields } from "./cbm-model";

type Overview = Schemas["ModelOverview"];
type Entity = Schemas["EntityOut"];

const entity = (name: string, domain: string, extra: Partial<Overview["entities"][number]> = {}): Overview["entities"][number] => ({
  name,
  label: name.replace("_", " "),
  domain,
  kind: "dimension",
  description: `The ${name}.`,
  fields: 10,
  needed: 4,
  required: 2,
  pii: 0,
  sensitive: 0,
  ...extra,
});

const MEMORY: Overview["memory"] = {
  fields: 42,
  organisations: 3,
  versions: 7,
  models: ["bge-small-en-v1.5"],
  last_at: "2026-12-01T10:00:00Z",
  shared_min_orgs: 2,
  shared_fields: 1,
  top_fields: [
    { entity: "customer", field: "email", rows: 5, organisations: 3 },
    { entity: "invoice", field: "issued_on", rows: 2, organisations: 1 },
  ],
};

const OVERVIEW: Overview = {
  model_version: "1.0.0",
  schema_version: "1.4.0",
  schema_revision: "0009",
  dictionary_version: "1.0.0",
  revisions: [
    { revision: "0001", cbm_version: "1.0.0" },
    { revision: "0009", cbm_version: "1.4.0" },
  ],
  tenants_by_version: [
    { cbm_version: "1.3.0", tenants: 2 },
    { cbm_version: "1.4.0", tenants: 5 },
    { cbm_version: null, tenants: 1 },
  ],
  entities: [
    entity("customer", "sales", { pii: 3 }),
    entity("employee", "people", { pii: 5, sensitive: 2 }),
    entity("invoice", "sales", { kind: "fact" }),
  ],
  templates: [
    {
      name: "tally_sales_register",
      version: 1,
      description: "Tally's sales register.",
      target: "invoice",
      children: ["invoice_line"],
      roles: 6,
      required_roles: ["voucher_no", "date"],
      min_roles: 4,
      parser: "xlsx",
      stream: null,
    },
    {
      name: "generic_customers",
      version: 2,
      description: "A customer list.",
      target: "customer",
      children: [],
      roles: 3,
      required_roles: [],
      min_roles: 2,
      parser: null,
      stream: null,
    },
  ],
  memory: MEMORY,
};

const field = (name: string, extra: Partial<Entity["fields"][number]> = {}): Entity["fields"][number] => ({
  name,
  type: "text",
  description: `The ${name}.`,
  synonyms: [],
  pii: "none",
  needed: false,
  required: false,
  columns: [name],
  ...extra,
});

const EMPLOYEE: Entity = {
  name: "employee",
  label: "Employee",
  domain: "people",
  kind: "dimension",
  description: "A person who works for the organisation.",
  synonyms: ["staff", "worker"],
  fields: [
    field("employee_code", { required: true, needed: true }),
    field("full_name", { pii: "pii", needed: true }),
    field("national_id", { pii: "sensitive_pii" }),
    field("department_id", { type: "ref", ref: "department" }),
    field("status", { type: "enum", values: ["active", "left"] }),
  ],
  common_fields: [field("source_system")],
};

describe("byDomain", () => {
  it("groups entities by domain in the order domains first appear", () => {
    expect(byDomain(OVERVIEW.entities).map(([d, es]) => [d, es.map((e) => e.name)])).toEqual([
      ["sales", ["customer", "invoice"]],
      ["people", ["employee"]],
    ]);
  });
});

describe("CbmModel", () => {
  it("shows the versions and how many tenant databases are behind", () => {
    render(<CbmModel data={OVERVIEW} />);
    expect(screen.getByText("v1.0.0")).toBeInTheDocument();
    expect(screen.getByText("1.4.0 (rev. 0009)")).toBeInTheDocument();
    expect(screen.getByText("3 not yet on 1.4.0: the rollout migrates them.")).toBeInTheDocument();
    const versions = within(screen.getByRole("table", { name: "Tenant databases by schema version" }));
    expect(versions.getByText("not recorded")).toBeInTheDocument();
    expect(screen.getByText("0009 → 1.4.0")).toBeInTheDocument();
  });

  it("says when every tenant database is current", () => {
    render(<CbmModel data={{ ...OVERVIEW, tenants_by_version: [{ cbm_version: "1.4.0", tenants: 5 }] }} />);
    expect(screen.getByText("All on 1.4.0.")).toBeInTheDocument();
  });

  it("links entities and templates to their fields", () => {
    render(<CbmModel data={OVERVIEW} />);
    const entities = within(screen.getByRole("table", { name: "Entities" }));
    expect(entities.getAllByRole("link").map((l) => l.textContent)).toEqual(["customer", "invoice", "employee"]);
    expect(entities.getByRole("link", { name: "employee" })).toHaveAttribute("href", "/model/employee");
    expect(entities.getByText("5 + 2 encrypted")).toBeInTheDocument();

    const templates = within(screen.getByRole("table", { name: "Mapping templates" }));
    expect(templates.getByRole("link", { name: "invoice" })).toHaveAttribute("href", "/model/invoice");
    expect(templates.getByText("invoice_line")).toBeInTheDocument();
    expect(templates.getByText("6 (voucher_no, date)")).toBeInTheDocument();
    expect(templates.getByText("3 (none)")).toBeInTheDocument();
    expect(templates.getByText("xlsx")).toBeInTheDocument();
    expect(templates.getByText("any source")).toBeInTheDocument();
  });

  it("counts Mapping Memory and marks the fields shared with others", () => {
    render(<CbmModel data={OVERVIEW} />);
    expect(screen.getByText("1 fields that at least 2 organisations agree on")).toBeInTheDocument();
    expect(screen.getByText("bge-small-en-v1.5")).toBeInTheDocument();
    const agreed = within(screen.getByRole("table", { name: "Most agreed fields" }));
    const row = (name: string) => within(agreed.getByText(name).closest("tr") as HTMLElement);
    expect(row("customer.email").getByText("shared")).toBeInTheDocument();
    expect(row("invoice.issued_on").queryByText("shared")).toBeNull();
  });

  it("says when sharing is off, and leaves out an empty memory", () => {
    const memory = { ...MEMORY, shared_min_orgs: 0, shared_fields: 0, top_fields: [], models: [] };
    render(<CbmModel data={{ ...OVERVIEW, memory }} />);
    expect(screen.getByText("off: each organisation learns from its own")).toBeInTheDocument();
    expect(screen.queryByRole("table", { name: "Most agreed fields" })).toBeNull();
    expect(screen.getByText("Embedding model").nextElementSibling).toHaveTextContent("—");
  });
});

describe("EntityFields", () => {
  it("lists the entity's fields, then the fields every entity has", () => {
    render(<EntityFields entity={EMPLOYEE} />);
    expect(screen.getByText("Also called: staff, worker")).toBeInTheDocument();
    const rows = within(screen.getByRole("table", { name: "Fields" })).getAllByRole("row");
    expect(rows.slice(1).map((r) => r.querySelector("td")?.textContent)).toEqual([
      "employee_code",
      "full_name",
      "national_id",
      "department_id",
      "status",
      "source_system",
    ]);
  });

  it("flags required, needed and personal fields, and links references", () => {
    render(<EntityFields entity={EMPLOYEE} />);
    const table = within(screen.getByRole("table", { name: "Fields" }));
    expect(table.getByText("required")).toBeInTheDocument();
    expect(table.getAllByText("needed")).toHaveLength(2);
    expect(table.getByText("pii")).toBeInTheDocument();
    expect(table.getByText("sensitive pii")).toBeInTheDocument();
    expect(table.getByRole("link", { name: "department" })).toHaveAttribute("href", "/model/department");
    expect(table.getByText("active, left")).toBeInTheDocument();
  });

  it("leaves out synonyms when there are none", () => {
    render(<EntityFields entity={{ ...EMPLOYEE, synonyms: [] }} />);
    expect(screen.queryByText(/Also called/)).toBeNull();
  });
});
