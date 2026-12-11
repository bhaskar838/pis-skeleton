import type { DryRunPreviewRow, DslValidateOut } from "@dcs/api-client";
import { render, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import { editable, fieldRows, links } from "@/lib/mapping";

import { checkText, completionResult, DslEditor } from "./mapping/dsl-editor";
import { graph } from "./mapping/link-canvas";
import { PreviewTable, previewColumns } from "./mapping/preview-table";

const SPEC = editable({
  target_entity: "person",
  also_creates: ["membership"],
  source_pk: 'trim(col("member_id"))',
  fields: { full_name: { expr: 'title(col("name"))', confidence: 0.95 } },
  child_mappings: { membership: { fields: { plan_name: { expr: 'col("plan")' } } } },
});
const COLUMNS = ["member_id", "name", "plan", "notes"];

function checked(extra: Partial<DslValidateOut> = {}): DslValidateOut {
  return { valid: true, type: "TEXT", expected: "TEXT", weight: 3, max_weight: 200, problem: null, completions: null, ...extra };
}

describe("the canvas graph", () => {
  it("has a node per column and per expression, and an edge per link", () => {
    const rows = fieldRows(SPEC);
    const { nodes, edges } = graph({ columns: COLUMNS, rows, links: links(SPEC, COLUMNS), selected: "full_name", target: "person" });
    expect(nodes.map((n) => n.id)).toEqual([
      "c:member_id",
      "c:name",
      "c:plan",
      "c:notes",
      "f:source_pk",
      "f:full_name",
      "f:membership.plan_name",
    ]);
    expect(nodes.find((n) => n.id === "c:notes")?.data).toEqual({ label: "notes", used: false });
    expect(nodes.find((n) => n.id === "f:source_pk")?.data.label).toBe("Source key");
    expect(nodes.find((n) => n.id === "f:membership.plan_name")?.data.label).toBe("membership · plan_name");
    expect(nodes.find((n) => n.id === "f:full_name")?.data).toMatchObject({ selected: true, confidence: 0.95 });
    expect(edges.map((e) => [e.source, e.target, e.animated])).toEqual([
      ["c:member_id", "f:source_pk", false],
      ["c:name", "f:full_name", true],
      ["c:plan", "f:membership.plan_name", false],
    ]);
  });
});

describe("the DSL editor", () => {
  it("turns the API's completions into CodeMirror's", () => {
    const result = completionResult(
      checked({
        completions: {
          start: 4,
          items: [
            { label: "trim", kind: "function", insert: "trim(", detail: "text → text" },
            { label: "name", kind: "column", insert: 'col("name")', detail: "column" },
          ],
        },
      }),
    );
    expect(result?.from).toBe(4);
    expect(result?.options).toEqual([
      { label: "trim", apply: "trim(", detail: "text → text", type: "function" },
      { label: "name", apply: 'col("name")', detail: "column", type: "property" },
    ]);
    expect(completionResult(checked({ completions: { start: 0, items: [] } }))).toBeNull();
    expect(completionResult(null)).toBeNull();
  });

  it("says what is wrong, or what the expression gives", () => {
    expect(checkText(checked({ valid: false, problem: { message: "no column 'nme'", line: 1, column: 5 } }))).toEqual({
      tone: "problem",
      text: "no column 'nme' (line 1, column 5)",
    });
    expect(checkText(checked({ valid: false, problem: { message: "too heavy", line: 0, column: 0 } }))?.text).toBe("too heavy");
    expect(checkText(checked({ valid: false }))?.tone).toBe("problem");
    expect(checkText(checked({ type: "TEXT", expected: "DATE" }))).toEqual({ tone: "ok", text: "Gives text; the field needs date." });
    expect(checkText(checked({ expected: null }))?.text).toBe("Gives text.");
    expect(checkText(null)).toBeNull();
  });

  it("types the expression it holds after a pause", async () => {
    const check = vi.fn(async () => checked({ valid: false, problem: { message: "no column 'nme'", line: 1, column: 5 } }));
    render(<DslEditor value={'col("nme")'} label="Expression for full_name" check={check} onChange={() => {}} delay={0} />);
    await waitFor(() => expect(screen.getByRole("status")).toHaveTextContent("no column 'nme'"));
    expect(check).toHaveBeenCalledWith('col("nme")');
  });
});

describe("the preview", () => {
  const rows: DryRunPreviewRow[] = [
    { row_no: 1, before: { name: " asha " }, after: { full_name: "Asha" }, reasons: [] },
    { row_no: 2, before: { name: null, plan: "Gold" }, after: { full_name: null }, reasons: ["missing_key"] },
  ];

  it("shows every column once, before and after", () => {
    expect(previewColumns(rows)).toEqual({ before: ["name", "plan"], after: ["full_name"] });
  });

  it("marks the rows that would not load", () => {
    render(<PreviewTable rows={rows} />);
    expect(screen.getByRole("table", { name: "Rows before and after" })).toBeInTheDocument();
    expect(screen.getByText("Asha")).toBeInTheDocument();
    expect(screen.getByText("missing_key")).toBeInTheDocument();
    expect(screen.getAllByText("—").length).toBe(3); // row 1 has no plan; row 2 has no name and no full name
  });

  it("says when there is nothing to show", () => {
    render(<PreviewTable rows={[]} />);
    expect(screen.getByText(/no rows to show/)).toBeInTheDocument();
  });
});
