import type { RunActionProposal } from "@dcs/api-client";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { type Block, type Evidence, type Insight, RENDERED, type VegaLiteSpec } from "@/lib/insights";

import example from "../../../contracts/examples/insight_result.v1.json";

// VegaChart (tested in insights.test.tsx) draws with vega-embed and a real browser's layout: a stand-in records
// what each block asked it to draw.
const drawn: { spec: VegaLiteSpec; label: string }[] = [];
vi.mock("./insights/vega-chart", () => ({
  VegaChart: ({ spec, label }: { spec: VegaLiteSpec; label: string }) => {
    drawn.push({ spec, label });
    return <div role="img" aria-label={label} />;
  },
}));

const refresh = vi.fn();
vi.mock("next/navigation", () => ({ useRouter: () => ({ refresh }) }));

const blocks = await import("./insights/blocks");

/** The contract's own example (contracts/examples/insight_result.v1.json): one insight with every block type. */
const EXAMPLE = example as unknown as { insights: Insight[]; action_proposals: Record<string, unknown>[] };
const INSIGHT = EXAMPLE.insights[0] as Insight;

function block<T extends Block>(type: string): T {
  const found = INSIGHT.blocks.find((b) => b.type === type);
  if (!found) throw new Error(`the example has no ${type} block`);
  return found as T;
}

const KEPT: RunActionProposal = {
  id: "0193a5c2-d1e0-7c3b-9f2a-4d6e8b0c1f99",
  key: "ap_1",
  title: "Send reminders for 23 overdue invoices",
  governance_level: 2,
  status: "open",
  proposal: EXAMPLE.action_proposals[0] as Record<string, unknown>,
  created_at: "2026-12-16T09:00:00Z",
  decided_at: null,
  approvals: 0,
  approvals_needed: 1,
  decisions: [],
};
const ME = "0193a5c2-0000-7000-8000-00000000000a";
const ASHA = "0193a5c2-0000-7000-8000-00000000000b";

beforeEach(() => {
  drawn.length = 0;
});

describe("InsightResult blocks (P3-T8b1)", () => {
  it("has a renderer for every block type of the contract's example", () => {
    expect([...new Set(INSIGHT.blocks.map((b) => b.type))].sort()).toEqual([...RENDERED].sort());
  });

  it("draws a group of KPIs with their deltas", () => {
    render(<blocks.KpiGroup block={block("kpi_group")} locale={{}} />);
    const group = screen.getByRole("region", { name: "This month" });
    expect(within(group).getByText("312")).toBeInTheDocument();
    expect(within(group).getByText("₹1,256.00")).toBeInTheDocument();
    expect(within(group).getByText("18 days")).toBeInTheDocument();
    expect(within(group).getByText("-4%")).toBeInTheDocument();
    expect(within(group).getByText("+10%").className).toMatch(/destructive/); // days to pay: down is good
  });

  it("draws a table by column kind, records linked to D-07, and says when the rows are a sample", () => {
    render(<blocks.TableView block={block("table")} locale={{}} />);
    expect(screen.getAllByRole("columnheader").map((h) => h.textContent)).toEqual(["Customer", "Name", "Revenue", "Share"]);
    const row = screen.getAllByRole("row")[1] as HTMLElement;
    expect(within(row).getByRole("link", { name: "0193a5c2-d1e0-7c3b-9f2a-4d6e8b0c1f23" })).toHaveAttribute(
      "href",
      "/studio/model/party/0193a5c2-d1e0-7c3b-9f2a-4d6e8b0c1f23",
    );
    expect(within(row).getByText("Sharma Traders")).toBeInTheDocument();
    expect(within(row).getByText("₹51,200.00")).toBeInTheDocument();
    expect(within(row).getByText("10.6%")).toBeInTheDocument();
    expect(screen.getByText("Showing 2 of 1,240 rows")).toBeInTheDocument();
  });

  it("draws segments with their size, share and figures", () => {
    render(<blocks.SegmentList block={block("segment_list")} locale={{}} />);
    const list = screen.getByRole("region", { name: "Customer segments" });
    expect(within(list).getByText("Loyal")).toBeInTheDocument();
    expect(within(list).getByText("210 · 17%")).toBeInTheDocument();
    expect(within(list).getByText("Bought every month for a year.")).toBeInTheDocument();
    expect(within(list).getByText("₹2,14,000.00")).toBeInTheDocument();
    expect(within(list).getByText("96 · 8%")).toBeInTheDocument();
  });

  it("draws a forecast with its interval, through the one chart renderer", () => {
    render(<blocks.Forecast block={block("forecast")} locale={{}} />);
    expect(screen.getByRole("img", { name: "Next three months, with its 80% prediction interval" })).toBeInTheDocument();
    expect(screen.getByText("₹40,100.00")).toBeInTheDocument();
    expect(screen.getByText("₹37,000.00 and ₹43,000.00")).toBeInTheDocument();
    const values = (drawn.at(-1)?.spec.data as { values: unknown[] }).values;
    expect(values).toContainEqual({ t: "2026-01", v: 37000, part: "Lower bound" });
    expect(values).toContainEqual({ t: "2025-12", v: 39200, part: "History" });
  });

  it("draws a tool's own chart and a timeseries through the same renderer", () => {
    render(
      <>
        <blocks.Chart block={block("chart")} />
        <blocks.Timeseries block={block("timeseries")} locale={{}} />
      </>,
    );
    expect(screen.getAllByRole("img", { name: "Revenue by month" })).toHaveLength(2);
    expect(drawn[0]?.spec.data).toEqual({
      values: [
        { month: "2025-11", revenue: 3750000 },
        { month: "2025-12", revenue: 3920000 },
      ],
    });
    expect(JSON.stringify(drawn[1]?.spec.data)).toContain("2025-12");
  });

  it("draws anomalies with their severity, value and what was expected", () => {
    render(<blocks.AnomalyList block={block("anomaly_list")} locale={{}} />);
    const item = screen.getByRole("listitem");
    expect(item).toHaveTextContent("medium");
    expect(item).toHaveTextContent("Sales far below a usual Thursday");
    expect(item).toHaveTextContent("2025-12-25");
    expect(item).toHaveTextContent("₹210.00 where ₹1,400.00 was expected");
    expect(item).toHaveTextContent("A holiday.");
  });

  it("draws a recommendation with its priority and impact", () => {
    render(<blocks.Recommendation block={block("recommendation")} />);
    const box = screen.getByRole("region", { name: "Chase the overdue invoices" });
    expect(box).toHaveTextContent("high priority");
    expect(box).toHaveTextContent("23 invoices are over 30 days overdue.");
    expect(box).toHaveTextContent("Impact: ₹4.1 lakh to collect");
  });

  it("draws the proposal the run kept, and says when it did not keep one", () => {
    const { unmount } = render(<blocks.ProposalCard proposal={KEPT} locale={{}} />);
    const card = screen.getByRole("region", { name: "Proposed: Send reminders for 23 overdue invoices" });
    expect(card).toHaveTextContent("Level 2");
    expect(card).toHaveTextContent("open");
    expect(card).toHaveTextContent("They are more than 30 days past due.");
    expect(within(card).getByRole("link", { name: "0193a5c2" })).toHaveAttribute(
      "href",
      "/studio/model/invoice/0193a5c2-d1e0-7c3b-9f2a-4d6e8b0c1f30",
    );
    expect(card).toHaveTextContent("For 1 invoice record");
    expect(card).toHaveTextContent("channelemail");
    expect(card).toHaveTextContent("Proposals are never carried out on their own.");
    unmount();
    // A proposal that names no record of its entity says nothing about records (not "For 0 party records").
    const general = { ...KEPT, proposal: { ...KEPT.proposal, target: { entity: "party", ids: [] } } };
    const { unmount: gone } = render(<blocks.ProposalCard proposal={general} locale={{}} />);
    expect(screen.getByRole("region", { name: `Proposed: ${KEPT.title}` })).not.toHaveTextContent(/record/);
    gone();
    render(<blocks.ProposalCard proposal={undefined} locale={{}} />);
    expect(screen.getByText("This proposal was not kept with the run.")).toBeInTheDocument();
  });

  it("shows who decided what, and offers the controls a person's permissions and the level allow", async () => {
    const decide = vi.fn().mockResolvedValue({ ok: true, message: "Approved: 1 of 2 approvals." });
    const four: RunActionProposal = {
      ...KEPT,
      governance_level: 4,
      approvals: 1,
      approvals_needed: 2,
      decisions: [
        { decision: "approve", decided_by: ASHA, comment: null, decided_at: "2026-12-16T09:05:00Z" },
        { decision: "comment", decided_by: ME, comment: "<b>Check the list</b>", decided_at: "2026-12-16T09:06:00Z" },
      ],
    };
    const deciding = { basic: true, elevated: true, me: ME, names: { [ASHA]: "Asha" } };
    const { unmount } = render(<blocks.ProposalCard proposal={four} locale={{}} decideWith={{ deciding, decide }} />);
    const card = screen.getByRole("region", { name: /^Proposed:/ });
    expect(card).toHaveTextContent("Level 4: needs two approvers");
    expect(card).toHaveTextContent("1 of 2 approvals");
    const history = within(card).getByRole("list", { name: "Decisions" });
    expect(within(history).getByText("Approved by Asha")).toBeInTheDocument();
    expect(within(history).getByText("Comment by You")).toBeInTheDocument();
    expect(within(history).getByText("<b>Check the list</b>")).toBeInTheDocument(); // a person's words, as text
    fireEvent.change(within(card).getByLabelText(/Comment/), { target: { value: "Fine by me" } });
    fireEvent.click(within(card).getByRole("button", { name: "Approve" }));
    await waitFor(() => expect(decide).toHaveBeenCalledTimes(1));
    const [id, decision, comment, key] = decide.mock.calls[0] ?? [];
    expect([id, decision, comment]).toEqual([KEPT.id, "approve", "Fine by me"]);
    expect(key).toMatch(/^[0-9a-f-]{36}$/);
    expect(await within(card).findByRole("status")).toHaveTextContent("Approved: 1 of 2 approvals.");
    expect(refresh).toHaveBeenCalled();
    unmount();

    // an analyst on the same proposal: may comment, not decide; having approved, a person waits for a second one
    render(
      <blocks.ProposalCard
        proposal={four}
        locale={{}}
        decideWith={{ deciding: { ...deciding, elevated: false, names: {} }, decide }}
      />,
    );
    expect(screen.queryByRole("button", { name: "Approve" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Reject" })).toBeNull();
    expect(screen.getByRole("button", { name: "Add comment" })).toBeDisabled(); // no words yet
    expect(screen.getByText("Approved by A colleague")).toBeInTheDocument();
  });

  it("offers nothing to decide once a proposal is closed, and a second approval only to someone else", () => {
    const decide = vi.fn();
    const deciding = { basic: true, elevated: true, me: ME, names: {} };
    const approvedByMe: RunActionProposal = {
      ...KEPT,
      governance_level: 4,
      approvals: 1,
      approvals_needed: 2,
      decisions: [{ decision: "approve", decided_by: ME, comment: null, decided_at: "2026-12-16T09:05:00Z" }],
    };
    const { unmount } = render(<blocks.ProposalCard proposal={approvedByMe} locale={{}} decideWith={{ deciding, decide }} />);
    expect(screen.queryByRole("button", { name: "Approve" })).toBeNull();
    expect(screen.getByRole("button", { name: "Reject" })).toBeInTheDocument();
    expect(screen.getByText("You approved it: a second person must approve it too.")).toBeInTheDocument();
    unmount();
    render(<blocks.ProposalCard proposal={{ ...KEPT, status: "rejected" }} locale={{}} decideWith={{ deciding, decide }} />);
    expect(screen.queryByRole("button", { name: "Approve" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Reject" })).toBeNull();
    expect(screen.getByRole("button", { name: "Add comment" })).toBeInTheDocument();
  });

  it("links the evidence into D-07: records by ID, and the entity filtered as the tool said", () => {
    const extra: Evidence[] = [
      { entity: "invoice", filter: [{ field: "status", op: "in", value: ["open", "overdue"] }] },
      { entity: "party", ids: Array.from({ length: 12 }, (_, i) => `0193a5c2-d1e0-7c3b-9f2a-4d6e8b0c1f${String(i).padStart(2, "0")}`) },
    ];
    render(<blocks.EvidenceList evidence={[...(INSIGHT.evidence ?? []), ...extra]} />);
    const section = screen.getByRole("region", { name: "Evidence" });
    expect(within(section).getByRole("link", { name: "(issued at at least 2024-12-01)" })).toHaveAttribute(
      "href",
      "/studio/model/invoice?filter=issued_at%3Age%3A2024-12-01",
    );
    expect(section).toHaveTextContent("Invoices in the last 12 months");
    expect(section).toHaveTextContent("1 party record");
    expect(section).toHaveTextContent("(status is one of open, overdue)"); // D-07 cannot filter so: words only
    expect(within(section).queryByRole("link", { name: /status/ })).toBeNull();
    expect(section).toHaveTextContent("12 party records");
    expect(section).toHaveTextContent("and 2 more");
  });

  it("keeps a tool's words as text", () => {
    const hostile = "<img src=x onerror=alert(1)>";
    const { container } = render(
      <>
        <blocks.Recommendation block={{ type: "recommendation", title: hostile, text: hostile, priority: "low" }} />
        <blocks.TableView
          block={{
            type: "table",
            columns: [{ key: "who", label: hostile, kind: "record", entity: "party" }],
            rows: [{ who: "javascript:alert(1)" }],
          }}
          locale={{}}
        />
      </>,
    );
    expect(container.querySelector("img")).toBeNull();
    expect(container.querySelector("a")).toBeNull(); // not an ID: no link
    expect(screen.getAllByText(hostile).length).toBeGreaterThanOrEqual(2);
  });
});
