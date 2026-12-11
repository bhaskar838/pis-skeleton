import type { Schemas } from "@dcs/api-client";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import { eventText, factRows, isFinal, kindLabel, queueHref, summary, tabCount, tabOf } from "@/lib/concierge";

import { CaseUpdateForm } from "./case-update-form";
import { CaseFacts, CaseHistory, CaseQueue } from "./concierge";

const updateConciergeCase = vi.fn(async (_: unknown, form: FormData) => ({
  ok: true,
  message: `saved ${String(form.get("status"))} ${String(form.get("assign"))}`,
}));
vi.mock("@/app/actions", () => ({ updateConciergeCase: (s: unknown, f: FormData) => updateConciergeCase(s, f) }));

type Row = Schemas["CaseRow"];
type List = Schemas["CaseList"];
type Detail = Schemas["CaseDetail"];

const ORG = "6f1c2d3e-4a5b-4c6d-8e7f-9a0b1c2d3e4f";

const HELP: Row = {
  id: "0193b4c2-7a1e-7c3d-8e9f-0a1b2c3d4e5f",
  org_id: ORG,
  tenant_id: "t_asking",
  org_name: "Asking Co",
  org_slug: "asking-co",
  kind: "mapping_help",
  status: "open",
  assignee: null,
  facts: {
    dataset_id: "8c1f9a52-41b5-4bb4-9a8b-2f0e1c3d4e5f",
    reason: "dry_run",
    rows: 120,
    columns: 6,
    version: 2,
    version_status: "DRAFT",
    target: "person",
    confidence: 0.62,
    review_reasons: ["not_auto_acceptable", "dry_run_failed"],
  },
  created_at: "2026-12-11T09:00:00Z",
  updated_at: null,
  resolved_at: null,
};

const PST: Row = {
  ...HELP,
  id: "0193b4c2-7a1e-7c3d-8e9f-0a1b2c3d4e60",
  kind: "unsupported_format",
  status: "in_progress",
  assignee: "ops@dcs.example",
  facts: { format: "pst", files: 1, uploads: 1 },
};

const LIST: List = {
  items: [PST, HELP],
  next_cursor: HELP.id,
  by_status: { open: 3, in_progress: 1, waiting_tenant: 0, resolved: 4, closed: 2 },
  open_by_kind: { unsupported_format: 1, mapping_help: 3 },
};

const OPENED: Schemas["CaseEvent"] = { ts: "2026-12-11T09:00:00Z", action: "concierge.case_opened", actor_type: "user", actor_id: "u-1", details: { kind: "mapping_help" } };
const TAKEN: Schemas["CaseEvent"] = {
  ts: "2026-12-11T10:00:00Z",
  action: "concierge.case_updated",
  actor_type: "staff",
  actor_id: "support-1",
  details: { kind: "mapping_help", status: "in_progress", previous: "open", assignee: "assigned" },
};

const DETAIL: Detail = { ...HELP, payload: HELP.facts, history: [OPENED, TAKEN] };

describe("concierge lib", () => {
  it("summarises each kind from its facts", () => {
    expect(summary(HELP)).toBe("Dry run fails: v2 → person, 120 rows × 6 columns");
    expect(summary({ kind: "mapping_help", facts: { reason: "x", version: 0 } })).toBe("Help: no mapping yet, 0 rows × 0 columns");
    expect(summary(PST)).toBe("pst: 1 file in 1 upload");
    expect(summary({ kind: "database_too_large", facts: { format: "bak", files: 2, uploads: 3 } })).toBe("bak: 2 files in 3 uploads");
    expect(summary({ kind: "something_new", facts: {} })).toBe("—");
    expect(kindLabel("something_new")).toBe("something new");
  });

  it("counts the tabs and reads the URL", () => {
    expect(tabCount(LIST.by_status, "active")).toBe(4);
    expect(tabCount(LIST.by_status, "all")).toBe(10);
    expect(tabCount(LIST.by_status, "resolved")).toBe(4);
    expect(tabCount({}, "closed")).toBe(0);
    expect(tabOf("resolved")).toBe("resolved");
    expect(tabOf("pending")).toBe("active");
    expect(tabOf(undefined)).toBe("active");
    expect(queueHref("active")).toBe("/concierge");
    expect(queueHref("all", "mapping_help", "c1")).toBe("/concierge?status=all&kind=mapping_help&cursor=c1");
    expect([isFinal("open"), isFinal("waiting_tenant"), isFinal("resolved"), isFinal("closed")]).toEqual([false, false, true, true]);
  });

  it("lists a case's facts, and an unknown kind's scalars", () => {
    expect(Object.fromEntries(factRows("mapping_help", HELP.facts))).toEqual({
      Reason: "Dry run fails",
      Dataset: "8c1f9a52-41b5-4bb4-9a8b-2f0e1c3d4e5f",
      Size: "120 rows × 6 columns",
      "Newest mapping": "v2 (DRAFT) → person",
      Confidence: "62%",
      "Why it waits": "below the auto-accept threshold; dry run failed",
    });
    expect(Object.fromEntries(factRows("mapping_help", { reason: "other" }))).toMatchObject({ "Newest mapping": "none yet", Confidence: "—", "Why it waits": "—" });
    expect(factRows("unsupported_format", { format: "pst", files: 3, recent: [{ upload_id: "u" }] })).toEqual([
      ["format", "pst"],
      ["files", "3"],
    ]);
  });

  it("reads the history", () => {
    expect(eventText(OPENED)).toBe("Opened");
    expect(eventText(TAKEN)).toBe("Open → In progress, taken");
    expect(eventText({ action: "concierge.case_updated", details: { assignee: "unassigned" } })).toBe("released");
    expect(eventText({ action: "concierge.case_updated", details: {} })).toBe("Updated");
    expect(eventText({ action: "staff.tenant.viewed", details: {} })).toBe("staff.tenant.viewed");
  });
});

describe("CaseQueue", () => {
  it("shows the tabs with counts, the kinds and the cases with their tenants", () => {
    render(<CaseQueue data={LIST} tab="active" kind={null} />);
    const tabs = within(screen.getByRole("navigation", { name: "Status" }));
    expect(tabs.getByRole("link", { name: "Active 4" })).toHaveAttribute("aria-current", "page");
    expect(tabs.getByRole("link", { name: "Resolved 4" })).toHaveAttribute("href", "/concierge?status=resolved");
    const kinds = within(screen.getByRole("navigation", { name: "Kind" }));
    expect(kinds.getByRole("link", { name: "Mapping help (3 open)" })).toHaveAttribute("href", "/concierge?kind=mapping_help");
    const table = within(screen.getByRole("table", { name: "Concierge cases" }));
    expect(table.getAllByRole("link", { name: "Asking Co" })[0]).toHaveAttribute("href", `/tenants/${ORG}`);
    expect(table.getByRole("link", { name: "Mapping help" })).toHaveAttribute("href", `/concierge/${HELP.id}`);
    expect(table.getByText("ops@dcs.example")).toBeInTheDocument();
    expect(table.getByText("nobody")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Older cases →" })).toHaveAttribute("href", `/concierge?cursor=${HELP.id}`);
  });

  it("says when a view is empty", () => {
    render(<CaseQueue data={{ items: [], by_status: {}, open_by_kind: {} }} tab="closed" kind="mapping_help" />);
    expect(screen.getByText("No cases here")).toBeInTheDocument();
    expect(screen.queryByRole("navigation", { name: "Kind" })).toBeNull();
  });
});

describe("a case", () => {
  it("shows its facts and history", () => {
    render(
      <>
        <CaseFacts data={{ ...DETAIL, status: "resolved", resolved_at: "2026-12-11T11:00:00Z", assignee: "support-1@dcs.example" }} />
        <CaseHistory data={DETAIL} />
      </>,
    );
    expect(screen.getByText("Resolved")).toBeInTheDocument();
    expect(screen.getByText("Closed")).toBeInTheDocument();
    expect(screen.getByText("v2 (DRAFT) → person")).toBeInTheDocument();
    const history = within(screen.getByRole("list", { name: "History" }));
    expect(history.getByText(/Opened/)).toBeInTheDocument();
    expect(history.getByText("by the customer")).toBeInTheDocument();
    expect(history.getByText("by support-1")).toBeInTheDocument();
  });

  it("says when nothing was recorded", () => {
    render(<CaseHistory data={{ ...DETAIL, history: [] }} />);
    expect(screen.getByText("No recorded events about this case.")).toBeInTheDocument();
  });

  it("sends a status and an assignment", async () => {
    render(<CaseUpdateForm caseId={HELP.id} status="open" assigned={false} />);
    expect(screen.queryByRole("option", { name: "Nobody" })).toBeNull();
    fireEvent.change(screen.getByLabelText("Status"), { target: { value: "in_progress" } });
    fireEvent.change(screen.getByLabelText("Assignee"), { target: { value: "me" } });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(screen.getByRole("status")).toHaveTextContent("saved in_progress me"));
    const form = updateConciergeCase.mock.calls[0]?.[1];
    expect(form?.get("case_id")).toBe(HELP.id);
  });

  it("offers to release a case someone has", () => {
    render(<CaseUpdateForm caseId={HELP.id} status="in_progress" assigned />);
    expect(screen.getByRole("option", { name: "Nobody" })).toBeInTheDocument();
  });
});
