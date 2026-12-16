import type { Recommendation, RecommendationItem, ToolActivation, ToolActivationList } from "@dcs/api-client";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

const refresh = vi.fn();
vi.mock("next/navigation", () => ({ useRouter: () => ({ refresh, push: vi.fn() }) }));

const { RecommendationView } = await import("./toolkit/recommendation-view");
const { AssessButton, WATCH_MS, WATCH_TIMES } = await import("./toolkit/recommendation-actions");

function item(extra: Partial<RecommendationItem> = {}): RecommendationItem {
  return {
    tool_id: "ref.revenue_by_month",
    version: "1.2.3",
    name: "Revenue by month",
    category: "finance.revenue",
    status: "primary",
    relevance: 0.82,
    eligible: true,
    core: true,
    overflow: false,
    factors: [],
    unlock_hints: [],
    explanation: { code: "primary", text: "Recommended because you have 6 months of invoices.", reasons: [] },
    ...extra,
  };
}

function recommendation(items: RecommendationItem[], extra: Partial<Recommendation> = {}): Recommendation {
  return {
    version: 3,
    created_at: new Date().toISOString(),
    drp_hash: null,
    drp_generated_at: null,
    profile_version: 1,
    scorer: "rule@1",
    settings: { relevant: 0.35, primary: 0.7, primary_cap: 5 },
    items,
    previous_version: 2,
    changes: [],
    ...extra,
  };
}

function activation(extra: Partial<ToolActivation> = {}): ToolActivation {
  return {
    tool_id: "ref.revenue_by_month",
    name: "Revenue by month",
    category: "finance.revenue",
    tier: "PRIMARY",
    status: "active",
    pinned_version: "1.2",
    version: "1.2.3",
    recommendation_version: 2,
    activated_at: "2026-12-13T09:00:00Z",
    updated_at: "2026-12-13T09:00:00Z",
    params_schema: {},
    schedule_default: null,
    schedule: { kind: "default", cron: null, timezone: "Asia/Kolkata", blocked: null },
    ...extra,
  };
}

function kit(extra: Partial<ToolActivationList> = {}): ToolActivationList {
  return { items: [], primary_cap: 5, primary_used: 0, addons_free: true, sandbox_minutes_month: 0, sandbox_minutes_quota: 3000, ...extra };
}

const ITEMS = [
  item(),
  item({ tool_id: "ref.customers", name: "Customer count", status: "secondary", relevance: 0.5 }),
  item({
    tool_id: "ref.churn",
    name: "Churn",
    status: "locked",
    explanation: { code: "locked", text: "Needs at least 3 months of payments; you have 1.", reasons: [] },
    unlock_hints: [
      {
        gaps: [{ path: "domains.finance.months", op: "gte", value: 3, negated: false, actual: 1 }],
        connectors: ["zoho_books", "razorpay"],
      },
    ],
  }),
  item({ tool_id: "ref.retail", name: "Footfall", status: "not_relevant", relevance: 0.1 }),
];

afterEach(() => {
  vi.useRealTimers();
  refresh.mockReset();
});

describe("T-01 recommendation", () => {
  it("shows each status with why, what unlocks a locked tool and what changed", () => {
    const changes = [
      { tool_id: "ref.customers", name: "Customer count", from: "locked" as const, to: "secondary" as const, kind: "unlocked" as const },
    ];
    render(
      <RecommendationView
        recommendation={recommendation(ITEMS, { changes })}
        toolkit={kit({ primary_used: 1 })}
        canManage
        activate={vi.fn()}
      />,
    );
    expect(screen.getByText(/Assessment 3 · .* · 1 of 5 primary tools activated · add-ons are free for now/)).toBeInTheDocument();
    expect(screen.getByRole("list", { name: "Changes since the last assessment" })).toHaveTextContent(
      "Customer count is unlocked: now add-on.",
    );
    expect(screen.getAllByRole("heading", { level: 2 }).map((h) => h.textContent)).toEqual([
      "Primary tools",
      "Add-ons",
      "Locked",
      "Not for this business",
    ]);
    const primary = screen.getByRole("article", { name: "Revenue by month" });
    expect(primary).toHaveTextContent("finance.revenue · version 1.2.3 · 82% relevant");
    expect(primary).toHaveTextContent("Recommended because you have 6 months of invoices.");
    const locked = screen.getByRole("article", { name: "Churn" });
    expect(within(locked).getByRole("list", { name: "What unlocks Churn" })).toHaveTextContent(
      "Data from Zoho Books or Razorpay.",
    );
    expect(within(locked).getByRole("link", { name: "Upload an export to unlock it" })).toHaveAttribute(
      "href",
      "/sources/upload",
    );
    expect(within(locked).queryByRole("button")).toBeNull();
    expect(within(screen.getByRole("article", { name: "Footfall" })).queryByRole("button")).toBeNull();
  });

  it("offers what each role and the plan allow", () => {
    const { unmount } = render(
      <RecommendationView recommendation={recommendation(ITEMS)} toolkit={kit()} canManage activate={vi.fn()} />,
    );
    expect(within(screen.getByRole("article", { name: "Revenue by month" })).getByRole("button")).toHaveTextContent("Activate");
    expect(within(screen.getByRole("article", { name: "Customer count" })).getByRole("button")).toHaveTextContent(
      "Activate add-on",
    );
    unmount();

    const full = render(
      <RecommendationView
        recommendation={recommendation(ITEMS)}
        toolkit={kit({ primary_used: 5, addons_free: false })}
        canManage
        activate={vi.fn()}
      />,
    );
    expect(screen.getByText(/All 5 primary places in your plan are taken/)).toBeInTheDocument();
    expect(screen.getByText("Add-ons can be bought once billing is available.")).toBeInTheDocument();
    expect(screen.queryAllByRole("button")).toEqual([]);
    full.unmount();

    render(<RecommendationView recommendation={recommendation(ITEMS)} toolkit={kit()} canManage={false} activate={vi.fn()} />);
    expect(screen.queryAllByRole("button")).toEqual([]); // a reader sees the recommendation only
  });

  it("shows an activated tool, and its new minor to move to", () => {
    render(
      <RecommendationView
        recommendation={recommendation([item({ version: "1.3.0" })])}
        toolkit={kit({ items: [activation()], primary_used: 1 })}
        canManage
        activate={vi.fn()}
      />,
    );
    const card = screen.getByRole("article", { name: "Revenue by month" });
    expect(card).toHaveTextContent("In your toolkit Primary, runs version 1.2.3.");
    expect(within(card).getByRole("button")).toHaveTextContent("Move to version 1.3");
  });

  it("activates through the server action and says what happened", async () => {
    const activate = vi
      .fn()
      .mockResolvedValueOnce({ ok: true, message: "Revenue by month is in your toolkit, version 1.2.3." })
      .mockResolvedValueOnce({ ok: false, error: "The plan includes 5 primary tools, and they are all activated." });
    render(<RecommendationView recommendation={recommendation([item()])} toolkit={kit()} canManage activate={activate} />);
    fireEvent.click(screen.getByRole("button", { name: "Activate" }));
    await waitFor(() => expect(screen.getByRole("status")).toHaveTextContent("is in your toolkit, version 1.2.3."));
    expect(activate).toHaveBeenCalledWith("ref.revenue_by_month");
    fireEvent.click(await screen.findByRole("button", { name: "Activate" })); // once the transition is over
    await waitFor(() => expect(screen.getByRole("alert")).toHaveTextContent("they are all activated"));
  });

  it("shows a tool's words as text", () => {
    const odd = item({ name: "<img src=x onerror=alert(1)>", explanation: { code: "primary", text: "<b>bold</b>", reasons: [] } });
    const { container } = render(
      <RecommendationView recommendation={recommendation([odd])} toolkit={kit()} canManage={false} activate={vi.fn()} />,
    );
    expect(container.querySelector("img")).toBeNull();
    expect(container.querySelector("b")).toBeNull();
    expect(screen.getByText("<b>bold</b>")).toBeInTheDocument();
  });
});

describe("T-01 assess again", () => {
  it("asks, then refreshes the page for a while to show the new recommendation", async () => {
    vi.useFakeTimers();
    const assess = vi.fn().mockResolvedValue({ ok: true, message: "Assessment requested." });
    render(<AssessButton assess={assess} />);
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Assess again" }));
    });
    expect(screen.getByRole("status")).toHaveTextContent("Assessment requested.");
    expect(screen.getByRole("button")).toBeDisabled();
    for (let i = 0; i < WATCH_TIMES + 3; i++) {
      await act(async () => {
        vi.advanceTimersByTime(WATCH_MS);
      });
    }
    expect(refresh).toHaveBeenCalledTimes(WATCH_TIMES);
    expect(screen.getByRole("button")).toBeEnabled();
  });

  it("says why it could not ask, and refreshes nothing", async () => {
    vi.useFakeTimers();
    const assess = vi.fn().mockResolvedValue({ ok: false, error: "The organisation is not ready yet." });
    render(<AssessButton assess={assess} label="Assess now" />);
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Assess now" }));
    });
    expect(screen.getByRole("alert")).toHaveTextContent("The organisation is not ready yet.");
    await act(async () => {
      vi.advanceTimersByTime(WATCH_MS * 3);
    });
    expect(refresh).not.toHaveBeenCalled();
  });
});
