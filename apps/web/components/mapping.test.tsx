import type { MappingVersion, MappingVersionSummary, TpsSummary } from "@dcs/api-client";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import { Workbench, type WorkbenchActions, type WorkbenchProps } from "./mapping/workbench";

// The canvas and the editor have their own tests (mapping-parts.test.tsx); here they are plain stand-ins.
vi.mock("./mapping/link-canvas", () => ({
  LinkCanvas: (p: { rows: { path: string }[]; onSelect: (path: string) => void; onLink: (c: string, path: string) => void }) => (
    <div>
      {p.rows.map((r) => (
        <button key={r.path} type="button" onClick={() => p.onSelect(r.path)}>
          field {r.path}
        </button>
      ))}
      <button type="button" onClick={() => p.onLink("joined", "date_of_birth")}>
        link joined
      </button>
    </div>
  ),
}));
vi.mock("./mapping/dsl-editor", () => ({
  DslEditor: (p: { value: string; label: string; readOnly?: boolean; onChange: (v: string) => void }) => (
    <textarea aria-label={p.label} defaultValue={p.value} readOnly={p.readOnly} onChange={(e) => p.onChange(e.target.value)} />
  ),
}));
vi.mock("next/link", () => ({ default: (p: { href: string; children: React.ReactNode }) => <a href={p.href}>{p.children}</a> }));

const DATASET = {
  id: "8b0c6f0e-6d0e-4a59-9a2f-6b2f6a8e1c11",
  name: "Members",
  row_count: 4,
  columns: ["member_id", "name", "joined"].map((name) => ({ name, original: name, type: "text" })),
};

function summary(version: number, status: string, extra: Partial<MappingVersionSummary> = {}): MappingVersionSummary {
  return {
    id: `spec-${version}`,
    dataset_id: DATASET.id,
    dataset_name: "Members",
    version,
    status: status as MappingVersionSummary["status"],
    target_entity: "person",
    also_creates: [],
    confidence: 0.8,
    proposed_by: "llm:zai.glm-5@map_fields@v3",
    auto_acceptable: false,
    dry_run_passed: false,
    created_at: "2026-12-11T09:00:00Z",
    decided_at: null,
    decided_by: null,
    ...extra,
  };
}

const V2 = summary(2, "DRAFT");
const V1 = summary(1, "ACCEPTED", { dry_run_passed: true });
const SELECTED: MappingVersion = {
  ...V2,
  spec: {
    mapping_spec_version: "2.0",
    target_entity: "person",
    source_pk: 'trim(col("member_id"))',
    fields: { full_name: { expr: 'title(col("name"))', confidence: 0.95 } },
    version: 2,
    status: "DRAFT",
  },
  dry_run: {
    passed: false,
    assertions: [{ name: "keys_unique", passed: false, reasons: ["1 row without a source key"] }],
  },
};
const TPS: TpsSummary[] = [
  { version: "1.0.1", hash: "sha256:" + "a".repeat(64), cbm_version: "0.12", reason: "accepted", created_by: "user:x", created_at: "2026-12-11T09:00:00Z", is_current: true, datasets: 1 },
  { version: "1.0.0", hash: "sha256:" + "b".repeat(64), cbm_version: "0.12", reason: "accepted", created_by: "rules:x", created_at: "2026-12-10T09:00:00Z", is_current: false, datasets: 1 },
];

function actions(extra: Partial<WorkbenchActions> = {}): WorkbenchActions {
  return {
    validateExpr: vi.fn(async () => ({ ok: false as const, error: "unused" })),
    saveEdit: vi.fn(async () => ({ ok: true as const, saved: { spec_id: "spec-3", dataset_id: DATASET.id, version: 3, status: "DRAFT" as const } })),
    dryRun: vi.fn(async () => ({
      ok: true as const,
      trial: { dataset_id: DATASET.id, preview_id: "p1", passed: true, sample_rows: 4, problems: [] },
      preview: {
        id: "p1",
        dataset_id: DATASET.id,
        created_at: "2026-12-11T09:00:00Z",
        summary: { passed: true },
        rows: [{ row_no: 1, before: { name: "asha" }, after: { full_name: "Asha" }, reasons: [] }],
      },
    })),
    decide: vi.fn(async (_d: string, specId: string, decision: "accept" | "reject") => ({
      ok: true as const,
      decided: {
        spec_id: specId,
        dataset_id: DATASET.id,
        version: 2,
        status: decision === "accept" ? ("ACCEPTED" as const) : ("REJECTED" as const),
        superseded: decision === "accept" ? "spec-1" : null,
        relinked: false,
      },
    })),
    replay: vi.fn(async (v: string | null) => ({ ok: true as const, started: { workflow_id: "wf:replay:t:x", tps_version: v } })),
    ...extra,
  };
}

function bench(extra: Partial<WorkbenchProps> = {}) {
  const props: WorkbenchProps = {
    dataset: DATASET,
    versions: [V2, V1],
    live: "spec-1",
    selected: SELECTED,
    tps: TPS,
    can: { write: true, approve: true, replay: true },
    actions: actions(),
    ...extra,
  };
  render(<Workbench {...props} />);
  return props;
}

describe("the Workbench", () => {
  it("shows the versions, the live one and the stored dry run", () => {
    bench();
    expect(screen.getByRole("navigation", { name: "Versions" })).toHaveTextContent("v2Draft");
    expect(screen.getByText("Live")).toBeInTheDocument();
    expect(screen.getByText("keys_unique: 1 row without a source key")).toBeInTheDocument();
    expect(screen.getByText(/Version 2, proposed by the model/)).toBeInTheDocument();
  });

  it("accepts a draft, which replaces the live version", async () => {
    const props = bench();
    fireEvent.click(screen.getByRole("button", { name: "Accept version 2" }));
    await waitFor(() => expect(screen.getByText(/replaces the live version/)).toBeInTheDocument());
    expect(props.actions.decide).toHaveBeenCalledWith(DATASET.id, "spec-2", "accept");
  });

  it("says when the tables that refer to an accepted one are loaded again (ADR-0193)", async () => {
    const decided = { spec_id: "spec-2", dataset_id: DATASET.id, version: 2, status: "ACCEPTED" as const };
    const decide = vi.fn(async () => ({ ok: true as const, decided: { ...decided, superseded: null, relinked: true } }));
    bench({ actions: actions({ decide }) });
    fireEvent.click(screen.getByRole("button", { name: "Accept version 2" }));
    expect(await screen.findByText(/loaded into the business model now\. The tables that refer to it are/)).toBeInTheDocument();
  });

  it("saves an edit as a new version on top of the latest", async () => {
    const props = bench({ selected: { ...SELECTED, id: "spec-1", version: 1, status: "ACCEPTED" } });
    expect(screen.queryByRole("button", { name: /Accept/ })).toBeNull(); // an accepted version is decided
    fireEvent.click(screen.getByRole("button", { name: "link joined" }));
    expect(screen.getByLabelText("Expression for date_of_birth")).toHaveValue('col("joined")');
    fireEvent.click(screen.getByRole("button", { name: "Save as a new version" }));
    await waitFor(() => expect(screen.getByText(/Saved as version 3, a draft/)).toBeInTheDocument());
    expect(props.actions.saveEdit).toHaveBeenCalledOnce();
    const [, base, spec] = vi.mocked(props.actions.saveEdit).mock.calls[0] ?? [];
    expect(base).toBe(2); // the newest version on the page, not the one being viewed
    expect(spec?.fields).toEqual({ full_name: { expr: 'title(col("name"))', confidence: 0.95 }, date_of_birth: { expr: 'col("joined")' } });
  });

  it("holds decisions while there are unsaved changes, and discards them", () => {
    bench();
    fireEvent.click(screen.getByRole("button", { name: "field full_name" }));
    fireEvent.change(screen.getByLabelText("Expression for full_name"), { target: { value: 'col("name")' } });
    expect(screen.getByRole("button", { name: "Accept version 2" })).toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: "Discard changes" }));
    expect(screen.getByRole("button", { name: "Accept version 2" })).toBeEnabled();
  });

  it("dry-runs what the person wrote and shows the rows", async () => {
    const props = bench();
    fireEvent.click(screen.getByRole("button", { name: "Dry run" }));
    await waitFor(() => expect(screen.getByRole("table", { name: "Rows before and after" })).toBeInTheDocument());
    expect(screen.getByText(/first 4 rows: it passes. Nothing was saved./)).toBeInTheDocument();
    expect(props.actions.dryRun).toHaveBeenCalledWith(DATASET.id, expect.objectContaining({ target_entity: "person" }));
  });

  it("shows why the API refused", async () => {
    bench({
      actions: actions({
        dryRun: vi.fn(async () => ({ ok: false as const, error: "The mapping does not compile for this dataset.", problems: ["/source_pk: no column 'id'"] })),
      }),
    });
    fireEvent.click(screen.getByRole("button", { name: "Dry run" }));
    await waitFor(() => expect(screen.getByText("/source_pk: no column 'id'")).toBeInTheDocument());
  });

  it("restores an older pipeline version after asking", async () => {
    const props = bench();
    fireEvent.click(screen.getByRole("button", { name: "Restore and rebuild" }));
    expect(screen.getByText("Make 1.0.0 current and rebuild?")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Yes" }));
    await waitFor(() => expect(screen.getByText(/Restoring pipeline version 1.0.0/)).toBeInTheDocument());
    expect(props.actions.replay).toHaveBeenCalledWith("1.0.0");
    await waitFor(() => expect(screen.getByRole("button", { name: "Rebuild" })).toBeEnabled()); // the first has finished
    fireEvent.click(screen.getByRole("button", { name: "Rebuild" }));
    fireEvent.click(screen.getByRole("button", { name: "Yes" }));
    await waitFor(() => expect(props.actions.replay).toHaveBeenCalledWith(null));
  });

  it("shows a reader the mapping without the buttons", () => {
    bench({ can: { write: false, approve: false, replay: false }, tps: null });
    for (const name of [/Accept/, /Reject/, "Dry run", "Save as a new version", "Restore and rebuild"]) {
      expect(screen.queryByRole("button", { name })).toBeNull();
    }
    expect(screen.queryByText("Pipeline history")).toBeNull();
    expect(screen.getByLabelText("Expression for source_pk")).toHaveAttribute("readonly");
  });

  it("starts a dataset without a mapping", () => {
    bench({ versions: [], live: null, selected: null, tps: [] });
    expect(screen.getByText(/has no mapping yet/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Dry run" })).toBeDisabled(); // choose what each row is first
    fireEvent.change(screen.getByLabelText("What each row is"), { target: { value: "person" } });
    expect(screen.getByRole("button", { name: "Dry run" })).toBeEnabled();
    expect(screen.getByText(/No pipeline version yet/)).toBeInTheDocument();
  });
});
