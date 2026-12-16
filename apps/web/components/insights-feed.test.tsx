import type { FeedInsight, ProposalItem } from "@dcs/api-client";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { readFilter } from "@/lib/feed";

// VegaChart and Narrative are tested in insights.test.tsx (vega-embed, react-markdown): stand-ins here.
vi.mock("./insights/vega-chart", () => ({
  VegaChart: ({ label }: { label: string }) => <div role="img" aria-label={label} />,
}));
vi.mock("./insights/narrative", () => ({ Narrative: ({ markdown }: { markdown: string }) => <p>{markdown}</p> }));

const refresh = vi.fn();
vi.mock("next/navigation", () => ({ useRouter: () => ({ refresh }) }));

const { FeedCard, FeedFilters, OlderLink, OpenProposals } = await import("./insights/feed-view");

const ME = "0193a5c2-0000-7000-8000-00000000000a";
const ASHA = "0193a5c2-0000-7000-8000-00000000000b";
const ID = "0193a5c2-d1e0-7c3b-9f2a-4d6e8b0c1f99";
const RUN = `run_${"a".repeat(32)}`;
const WHO = { me: ME, names: { [ASHA]: "Asha" } };

function item(changes: Partial<FeedInsight> = {}): FeedInsight {
  return {
    id: ID,
    run_id: RUN,
    tool_id: "ref.churn",
    tool_version: "1.2.0",
    key: "churn",
    title: "Members at risk",
    summary: "<b>12</b> members stopped coming",
    importance: "high",
    insight: {
      id: "churn",
      title: "as the tool wrote it",
      summary: "<b>12</b> members stopped coming",
      importance: "high",
      blocks: [{ type: "kpi", label: "At risk", value: 12, unit: "count" }],
    },
    created_at: "2026-12-16T09:00:00Z",
    run_finished_at: "2026-12-16T09:01:00Z",
    latest: true,
    pin: null,
    proposals: [],
    ...changes,
  };
}

const PROPOSAL: ProposalItem = {
  id: "0193a5c2-d1e0-7c3b-9f2a-4d6e8b0c1f77",
  key: "call",
  title: "Call the members at risk",
  governance_level: 1,
  status: "open",
  proposal: { rationale: "They stopped coming." },
  created_at: "2026-12-16T09:00:00Z",
  decided_at: null,
  approvals: 0,
  approvals_needed: 1,
  decisions: [],
  run_id: RUN,
  tool_id: "ref.churn",
};

beforeEach(() => {
  refresh.mockReset();
});

describe("T-06's feed (P3-T8c2)", () => {
  it("shows an insight with its tool, its run and its words as text", () => {
    render(<FeedCard item={item()} locale={{}} who={WHO} />);
    const card = screen.getByRole("article", { name: "Members at risk" });
    expect(within(card).getByText("ref.churn")).toBeTruthy();
    expect(within(card).getByRole("link", { name: /Run of/ }).getAttribute("href")).toBe(
      `/toolkit/tools/ref.churn/runs/${RUN}`,
    );
    expect(within(card).getByRole("link", { name: "Open" }).getAttribute("href")).toBe(`/insights/${ID}`);
    expect(within(card).getByText("<b>12</b> members stopped coming")).toBeTruthy();
    expect(card.querySelector("b")).toBeNull();
    expect(within(card).queryByText(/an earlier run/)).toBeNull();
    expect(within(card).queryByRole("button", { name: "Pin" })).toBeNull(); // no permission, no control
    expect(within(card).getByRole("button", { name: "Copy link" })).toBeTruthy();
  });

  it("says who pinned it and that it is from an earlier run", () => {
    render(
      <FeedCard
        item={item({ latest: false, pin: { pinned_by: ASHA, pinned_at: "2026-12-16T10:00:00Z" } })}
        locale={{}}
        who={WHO}
      />,
    );
    expect(screen.getByText("Pinned by Asha")).toBeTruthy();
    expect(screen.getByText(/an earlier run/)).toBeTruthy();
  });

  it("pins and unpins through the action, then refreshes", async () => {
    const pin = vi.fn().mockResolvedValue({ ok: true, message: "Pinned." });
    const { rerender } = render(<FeedCard item={item()} locale={{}} who={WHO} pin={pin} />);
    fireEvent.click(screen.getByRole("button", { name: "Pin" }));
    await waitFor(() => expect(refresh).toHaveBeenCalled());
    expect(pin).toHaveBeenCalledWith(ID, true);
    rerender(
      <FeedCard item={item({ pin: { pinned_by: ME, pinned_at: "2026-12-16T10:00:00Z" } })} locale={{}} who={WHO} pin={pin} />,
    );
    expect(screen.getByText("Pinned by You")).toBeTruthy();
    const unpin = screen.getByRole("button", { name: "Unpin" });
    expect(unpin.getAttribute("aria-pressed")).toBe("true");
    fireEvent.click(unpin);
    await waitFor(() => expect(pin).toHaveBeenLastCalledWith(ID, false));
  });

  it("shows the API's refusal as it words it", async () => {
    const pin = vi.fn().mockResolvedValue({ ok: false, error: "You do not have permission to do this." });
    render(<FeedCard item={item()} locale={{}} who={WHO} pin={pin} />);
    fireEvent.click(screen.getByRole("button", { name: "Pin" }));
    expect((await screen.findByRole("alert")).textContent).toBe("You do not have permission to do this.");
    expect(refresh).not.toHaveBeenCalled();
  });

  it("copies the insight's in-app link", async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, "clipboard", { value: { writeText }, configurable: true });
    render(<FeedCard item={item()} locale={{}} who={WHO} />);
    fireEvent.click(screen.getByRole("button", { name: "Copy link" }));
    await screen.findByRole("button", { name: "Link copied" });
    expect(writeText).toHaveBeenCalledWith(`${window.location.origin}/insights/${ID}`);
  });

  it("says so when an insight breaks the contract", () => {
    render(<FeedCard item={item({ insight: { id: "x" } })} locale={{}} who={WHO} />);
    expect(screen.getByText(/does not keep to the result contract/)).toBeTruthy();
  });

  it("keeps the filters in a GET form with the current values", () => {
    const filter = readFilter({ tool: "ref.churn", importance: "high", days: "30", scope: "all", pinned: "1", q: "late" });
    render(<FeedFilters filter={filter} tools={["ref.churn", "ref.revenue_by_month"]} />);
    const form = screen.getByRole("form", { name: "Filter insights" });
    expect(form.getAttribute("method")).toBe("get");
    expect((screen.getByLabelText("Tool") as HTMLSelectElement).value).toBe("ref.churn");
    expect((screen.getByLabelText("Importance") as HTMLSelectElement).value).toBe("high");
    expect((screen.getByLabelText("Period") as HTMLSelectElement).value).toBe("30");
    expect((screen.getByLabelText("Runs") as HTMLSelectElement).value).toBe("all");
    expect((screen.getByLabelText("Pinned only") as HTMLInputElement).checked).toBe(true);
    expect((screen.getByLabelText("Search") as HTMLInputElement).value).toBe("late");
    expect(screen.getByRole("link", { name: "Clear" }).getAttribute("href")).toBe("/insights");
  });

  it("links to older insights only when there are more", () => {
    const filter = readFilter({ tool: "ref.churn" });
    const { rerender } = render(<OlderLink filter={filter} cursor={null} />);
    expect(screen.queryByRole("link")).toBeNull();
    rerender(<OlderLink filter={filter} cursor="c2" />);
    expect(screen.getByRole("link", { name: "Older insights" }).getAttribute("href")).toBe(
      "/insights?tool=ref.churn&cursor=c2",
    );
  });

  it("lists the proposals waiting for a decision, with the controls their level allows", () => {
    const decide = vi.fn();
    const deciding = { basic: true, elevated: false, ...WHO };
    const { rerender } = render(<OpenProposals items={[]} more={false} locale={{}} />);
    expect(screen.getByText("No proposal waits for a decision.")).toBeTruthy();
    rerender(<OpenProposals items={[PROPOSAL]} more locale={{}} decideWith={{ deciding, decide }} />);
    expect(screen.getByRole("link", { name: "Its run" }).getAttribute("href")).toBe(`/toolkit/tools/ref.churn/runs/${RUN}`);
    const actions = screen.getByRole("group", { name: "Decide: Call the members at risk" });
    expect(within(actions).getByRole("button", { name: "Approve" })).toBeTruthy();
    expect(screen.getByText("The 1 newest are shown.")).toBeTruthy();
  });
});
