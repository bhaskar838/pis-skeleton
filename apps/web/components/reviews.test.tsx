import type { ReviewItem } from "@dcs/api-client";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import { domainRows } from "@/lib/readiness";
import { DRP } from "@/test/drp";

import { ReadinessReport } from "./readiness/readiness-report";
import { ReviewQueue, type ReviewQueueProps } from "./reviews/review-queue";

vi.mock("next/link", () => ({ default: (p: { href: string; children: React.ReactNode }) => <a href={p.href}>{p.children}</a> }));

function spec(name: string, specId: string, reasons: string[], created = "2026-12-11T09:00:00Z"): ReviewItem {
  return {
    id: `review-${specId}`,
    kind: "mapping_spec",
    status: "open",
    dataset_id: `dataset-${specId}`,
    dataset_name: name,
    batch_id: null,
    payload: { spec_id: specId, version: 1, target_entity: "person", reasons, failed_checks: reasons.includes("dry_run_failed") ? ["keys_unique"] : [] },
    created_at: created,
    resolved_at: null,
    resolved_by: null,
  };
}

const ITEMS: ReviewItem[] = [
  spec("Members", "s1", ["not_auto_acceptable"]),
  spec("Invoices", "s2", ["not_auto_acceptable", "dry_run_failed"]),
  spec("Leads", "s3", ["edited", "live_version"]),
  {
    ...spec("Notes", "s4", []),
    kind: "dataset_unmapped",
    payload: { reasons: ["no column looks like a key"] },
    created_at: "2026-12-01T09:00:00Z",
  },
];

function queue(extra: Partial<ReviewQueueProps> = {}) {
  const props: ReviewQueueProps = {
    items: ITEMS,
    canDecide: true,
    decideMany: vi.fn(async (ids: string[]) => ({ ok: true as const, outcomes: ids.map((specId) => ({ specId, ok: true })) })),
    ...extra,
  };
  render(<ReviewQueue {...props} />);
  return props;
}

function rowOf(name: string): HTMLElement {
  const row = screen.getByRole("link", { name }).closest("tr");
  if (!row) throw new Error(`no row for ${name}`);
  return row;
}

describe("the review queue", () => {
  it("lists what holds data back first, with why", () => {
    queue();
    const names = screen.getAllByRole("link").map((a) => a.textContent);
    expect(names).toEqual(["Invoices", "Notes", "Members", "Leads"]); // both high: the newer first
    expect(within(rowOf("Invoices")).getByText("High")).toBeInTheDocument();
    expect(within(rowOf("Invoices")).getByText("Failed: keys_unique")).toBeInTheDocument();
    expect(within(rowOf("Notes")).getByText("no column looks like a key")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Members" })).toHaveAttribute("href", "/studio/mapping/dataset-s1?version=1");
  });

  it("accepts only the versions that may be accepted together, after asking", async () => {
    const props = queue();
    fireEvent.click(screen.getByLabelText("Select every mapping"));
    expect(screen.getByText("3 selected")).toBeInTheDocument(); // the unmapped dataset has no version to decide
    expect(screen.getByText(/is accepted in the Workbench/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Accept selected (1)" }));
    expect(screen.getByText(/Accept 1 version\?/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Yes" }));
    await waitFor(() => expect(screen.getByText("1 version accepted.")).toBeInTheDocument());
    expect(props.decideMany).toHaveBeenCalledWith(["s1"], "accept");
  });

  it("rejects several, and says which could not be", async () => {
    const props = queue({
      decideMany: vi.fn(async (ids: string[]) => ({
        ok: true as const,
        outcomes: ids.map((specId) => (specId === "s3" ? { specId, ok: false, error: "Another version is live." } : { specId, ok: true })),
      })),
    });
    fireEvent.click(screen.getByLabelText("Select Invoices"));
    fireEvent.click(screen.getByLabelText("Select Leads"));
    fireEvent.click(screen.getByRole("button", { name: "Reject selected (2)" }));
    fireEvent.click(screen.getByRole("button", { name: "Yes" }));
    await waitFor(() => expect(screen.getByText("1 version rejected; 1 could not be.")).toBeInTheDocument());
    expect(screen.getByText("Leads: Another version is live.")).toBeInTheDocument();
    expect(props.decideMany).toHaveBeenCalledWith(["s2", "s3"], "reject");
    expect(screen.getByLabelText("Select Invoices")).not.toBeChecked();
  });

  it("shows the refusal of the whole request", async () => {
    queue({ decideMany: vi.fn(async () => ({ ok: false as const, error: "Choose between 1 and 50 versions." })) });
    fireEvent.click(screen.getByLabelText("Select Members"));
    fireEvent.click(screen.getByRole("button", { name: "Reject selected (1)" }));
    fireEvent.click(screen.getByRole("button", { name: "No" }));
    fireEvent.click(screen.getByRole("button", { name: "Reject selected (1)" }));
    fireEvent.click(screen.getByRole("button", { name: "Yes" }));
    await waitFor(() => expect(screen.getByRole("alert")).toHaveTextContent("Choose between 1 and 50 versions."));
  });

  it("shows a reader the items without the actions", () => {
    queue({ canDecide: false });
    expect(screen.queryByRole("toolbar")).toBeNull();
    expect(screen.queryByRole("checkbox")).toBeNull();
    expect(screen.getAllByRole("row")).toHaveLength(5);
  });
});

describe("the readiness report", () => {
  it("shows each domain, the business signals and what to do next", () => {
    render(<ReadinessReport drp={DRP} domains={domainRows(DRP)} />);
    expect(screen.getByText(/0 of 11 domains ready/)).toBeInTheDocument();
    const table = screen.getByRole("table", { name: "Readiness by domain" });
    const finance = within(table).getByText("Finance").closest("tr");
    expect(finance).toHaveTextContent("Partial");
    expect(finance).toHaveTextContent("6 months (2026-06-01 to 2026-11-01)");
    expect(screen.getByText("Subscriptions")).toBeInTheDocument();
    expect(screen.getByText("75 % of typed customers")).toBeInTheDocument();
    const tips = screen.getByRole("list", { name: "Suggestions" });
    expect(within(tips).getByText("Connect your CRM's leads and opportunities to add sales.")).toBeInTheDocument();
    const entities = screen.getByRole("table", { name: "Entities with data" });
    expect(within(entities).getByText("Membership").closest("tr")).toHaveTextContent("5 h ago");
  });

  it("says when every domain with data is ready", () => {
    const ready = { ...DRP, domains: { ...DRP.domains, party: "READY", finance: "READY", operations: "READY" } } as typeof DRP;
    const rows = domainRows(ready).filter((r) => r.readiness === "READY" || r.domain === "generic");
    render(<ReadinessReport drp={ready} domains={rows} />);
    expect(screen.getByText("Every domain with data is ready.")).toBeInTheDocument();
  });
});
