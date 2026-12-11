import { describe, expect, it } from "vitest";

import {
  actorLabel,
  changed,
  columnExpr,
  columnRefs,
  confidenceText,
  confidenceTone,
  decisions,
  editable,
  type EditableSpec,
  failedAssertions,
  fieldRows,
  latestPerDataset,
  links,
  unusedColumns,
  withExpr,
  withoutField,
  workbenchHref,
} from "./mapping";

const DOC = {
  mapping_spec_version: "2.0",
  dataset_id: "8b0c6f0e-6d0e-4a59-9a2f-6b2f6a8e1c11",
  version: 3,
  status: "DRAFT",
  target_entity: "person",
  also_creates: ["membership"],
  source_pk: 'trim(col("member_id"))',
  fields: {
    full_name: { expr: 'title(trim(col("name")))', confidence: 0.95, decided_by: "llm:zai.glm-5@map_fields@v3" },
    "attributes.tier": { expr: 'col("plan")', confidence: 0.62 },
  },
  child_mappings: { membership: { fields: { plan_name: { expr: 'col("plan")' }, fee_minor: { expr: 'to_minor(parse_amount(col("fee"), "en_IN"), "INR")' } } } },
  provenance: { proposer: "rules:seeded@1" },
};

describe("the editable spec", () => {
  it("keeps what a person writes and drops what the worker sets", () => {
    const spec = editable(DOC);
    expect(Object.keys(spec).sort()).toEqual(["also_creates", "child_mappings", "fields", "source_pk", "target_entity"]);
    expect(spec.fields.full_name).toEqual(DOC.fields.full_name);
    expect(editable({}).fields).toEqual({});
  });

  it("lists the source key, the target's fields, then each child's", () => {
    const rows = fieldRows(editable(DOC));
    expect(rows.map((r) => r.path)).toEqual([
      "source_pk",
      "full_name",
      "attributes.tier",
      "membership.plan_name",
      "membership.fee_minor",
    ]);
    expect(rows[1]).toMatchObject({ entity: "person", confidence: 0.95, decidedBy: "llm:zai.glm-5@map_fields@v3" });
    expect(rows[3]).toMatchObject({ entity: "membership", field: "plan_name", confidence: null });
  });

  it("changes, adds and removes expressions", () => {
    const spec = editable(DOC);
    const typed = withExpr(spec, "full_name", 'col("name")');
    expect(typed.fields.full_name).toEqual({ expr: 'col("name")' }); // the person wrote it: no confidence
    expect(withExpr(spec, "source_pk", 'col("id")').source_pk).toBe('col("id")');
    expect(withExpr(spec, "attributes.tier", '"gold"').fields["attributes.tier"]).toEqual({ expr: '"gold"' });
    expect(withExpr(spec, "membership.currency", '"INR"').child_mappings?.membership?.fields.currency).toEqual({ expr: '"INR"' });
    expect(withoutField(spec, "source_pk")).toBe(spec);
    expect(Object.keys(withoutField(spec, "full_name").fields)).toEqual(["attributes.tier"]);
    const one = withoutField(spec, "membership.plan_name");
    expect(Object.keys(one.child_mappings?.membership?.fields ?? {})).toEqual(["fee_minor"]);
    const none = withoutField(one, "membership.fee_minor");
    expect(none.child_mappings).toBeUndefined();
    expect(none.also_creates).toBeUndefined();
    expect(spec.fields.full_name?.confidence).toBe(0.95); // the original is untouched
  });

  it("knows when the person changed something", () => {
    const spec = editable(DOC);
    expect(changed(spec, editable(structuredClone(DOC)))).toBe(false);
    const reordered = { ...spec, fields: Object.fromEntries(Object.entries(spec.fields).reverse()) };
    expect(changed(spec, reordered)).toBe(false);
    expect(changed(spec, withExpr(spec, "full_name", 'col("name")'))).toBe(true);
  });
});

describe("column links", () => {
  it("reads col() references, escapes included, each once", () => {
    expect(columnRefs('concat(col("first"), " ", col("last"), col("first"))')).toEqual(["first", "last"]);
    expect(columnRefs('col( "say \\"hi\\"" )')).toEqual(['say "hi"']);
    expect(columnRefs('lookup(plans, "plan", col("plan"), "tier")')).toEqual(["plan"]);
    expect(columnRefs('"col(\\"x\\")"')).toEqual([]); // inside a string literal, col is not a call
    expect(columnExpr('say "hi"')).toBe('col("say \\"hi\\"")');
    expect(columnRefs(columnExpr('a\\b "c"'))).toEqual(['a\\b "c"']);
  });

  it("links known columns to the fields that read them", () => {
    const spec = editable(DOC);
    const columns = ["member_id", "name", "plan", "fee", "joined"];
    expect(links(spec, columns)).toEqual([
      { column: "member_id", path: "source_pk" },
      { column: "name", path: "full_name" },
      { column: "plan", path: "attributes.tier" },
      { column: "plan", path: "membership.plan_name" },
      { column: "fee", path: "membership.fee_minor" },
    ]);
    expect(unusedColumns(spec, columns)).toEqual(["joined"]);
    expect(links(spec, ["name"])).toEqual([{ column: "name", path: "full_name" }]);
  });
});

describe("labels", () => {
  it("shows confidence as a chip", () => {
    expect([0.95, 0.9, 0.8, 0.5, null].map(confidenceTone)).toEqual(["success", "success", "warning", "danger", "neutral"]);
    expect(confidenceText(0.954)).toBe("95 %");
    expect(confidenceText(null)).toBe("set by hand");
  });

  it("names who proposed or decided", () => {
    expect(actorLabel("user:7c1e6a52-3f0e-4d43-9a1b-2b5f0c1d9e77")).toBe("a person");
    expect(actorLabel("llm:zai.glm-5@map_fields@v3")).toBe("the model");
    expect(actorLabel("template:tally_vouchers@1")).toBe("template tally_vouchers");
    expect(actorLabel("rules:classify@2")).toBe("the rules");
    expect(actorLabel(null)).toBe("");
  });

  it("offers the decisions a status allows", () => {
    expect(decisions("DRAFT")).toEqual({ accept: true, reject: true });
    expect(decisions("AUTO_ACCEPTED")).toEqual({ accept: true, reject: false });
    for (const s of ["ACCEPTED", "REJECTED", "SUPERSEDED"] as const) expect(decisions(s)).toEqual({ accept: false, reject: false });
  });

  it("lists the failed assertions of a dry run's summary", () => {
    const summary = {
      passed: false,
      assertions: [
        { name: "values_parse", passed: true, reasons: [] },
        { name: "keys_unique", passed: false, reasons: ["1 row without a source key"] },
        { name: "rows_load", passed: false, reasons: ["2 of 4 rows load (50.0 %)", 7] },
      ],
    };
    expect(failedAssertions(summary)).toEqual(["keys_unique: 1 row without a source key", "rows_load: 2 of 4 rows load (50.0 %)"]);
    expect(failedAssertions(null)).toEqual([]);
    expect(failedAssertions({ assertions: "nope" })).toEqual([]);
  });

  it("keeps each dataset's newest version, drafts first", () => {
    const v = (dataset_id: string, version: number, status: string) => ({ dataset_id, version, status });
    const items = [v("a", 3, "ACCEPTED"), v("b", 2, "DRAFT"), v("a", 2, "SUPERSEDED"), v("c", 1, "REJECTED"), v("b", 1, "ACCEPTED")];
    expect(latestPerDataset(items).map((i) => `${i.dataset_id}${i.version}`)).toEqual(["b2", "a3", "c1"]);
  });

  it("links to a dataset's Workbench", () => {
    expect(workbenchHref("abc")).toBe("/studio/mapping/abc");
    expect(workbenchHref("abc", 2)).toBe("/studio/mapping/abc?version=2");
  });
});

// Types only: an EditableSpec built by hand compiles.
const _spec: EditableSpec = { target_entity: "person", source_pk: 'col("id")', fields: {} };
void _spec;
