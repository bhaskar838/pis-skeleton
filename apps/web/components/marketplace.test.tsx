import type {
  OfferedTool,
  OfferedToolDetail,
  OfferedToolList,
  RecommendationItem,
  ToolActivation,
  ToolActivationList,
  ToolRunSummary,
} from "@dcs/api-client";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

vi.mock("next/navigation", () => ({ useRouter: () => ({ refresh: vi.fn(), push: vi.fn() }) }));

const { MarketplaceView } = await import("./toolkit/marketplace-view");
const { ToolDetailView } = await import("./toolkit/tool-detail");

const INR = { amount_minor: 49900, currency: "INR", period: "month" as const };

function offered(extra: Partial<OfferedTool> = {}): OfferedTool {
  return {
    id: "ref.revenue_by_month",
    name: "Revenue by month",
    category: "finance.revenue",
    kind: "analysis",
    description: "Monthly invoiced revenue.",
    version: "1.1.0",
    primary_eligible: true,
    addon_price: null,
    outputs: ["kpi", "timeseries"],
    ...extra,
  };
}

function detail(extra: Partial<OfferedToolDetail> = {}): OfferedToolDetail {
  return {
    ...offered(),
    requirements: [
      { index: 0, text: "invoice data" },
      { index: 1, text: "at least 3 months of invoice data" },
    ],
    reads: ["invoice", "payment"],
    schedule_default: "0 6 * * *",
    ...extra,
  };
}

function item(extra: Partial<RecommendationItem> = {}): RecommendationItem {
  return {
    tool_id: "ref.revenue_by_month",
    version: "1.1.0",
    name: "Revenue by month",
    category: "finance.revenue",
    status: "locked",
    relevance: 0.8,
    eligible: false,
    core: true,
    overflow: false,
    factors: [],
    requirements: [
      { index: 0, held: true },
      { index: 1, held: false },
    ],
    unlock_hints: [
      { gaps: [{ path: "entities.invoice.history.months", op: "gte", value: 3, negated: false, actual: 1 }], connectors: ["tally_prime"] },
    ],
    explanation: { code: "locked", text: "Locked: it needs at least 3 months of invoice data.", reasons: [] },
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
    pinned_version: "1.1",
    version: "1.1.0",
    recommendation_version: 2,
    activated_at: "2026-12-15T09:00:00Z",
    updated_at: "2026-12-15T09:00:00Z",
    params_schema: {},
    schedule_default: null,
    schedule: { kind: "default", cron: null, timezone: "Asia/Kolkata", blocked: null },
    ...extra,
  };
}

function kit(extra: Partial<ToolActivationList> = {}): ToolActivationList {
  return { items: [], primary_cap: 5, primary_used: 0, addons_free: false, sandbox_minutes_month: 0, sandbox_minutes_quota: 3000, ...extra };
}

const LIST: OfferedToolList = {
  items: [
    offered({ id: "ref.churn", name: "Churn", category: "customers.churn", kind: "forecast", addon_price: INR, primary_eligible: false }),
    offered(),
    offered({ id: "ref.footfall", name: "Footfall", category: "retail.visits", outputs: [] }),
  ],
  categories: [
    { category: "customers", count: 1 },
    { category: "finance", count: 1 },
    { category: "retail", count: 1 },
  ],
};

describe("T-02 marketplace", () => {
  it("lists every tool with where it stands for the business, its price and a link to it", () => {
    render(
      <MarketplaceView
        list={LIST}
        filters={{ q: "", category: null }}
        items={[item({ tool_id: "ref.churn", status: "secondary" }), item()]}
        activations={[activation()]}
        addonsFree={false}
      />,
    );
    expect(screen.getByRole("textbox", { name: "Search tools" })).toHaveValue("");
    const nav = screen.getByRole("navigation", { name: "Categories" });
    expect(within(nav).getAllByRole("link").map((a) => a.textContent)).toEqual([
      "All (3)",
      "Customers (1)",
      "Finance (1)",
      "Retail (1)",
    ]);
    expect(within(nav).getByRole("link", { name: "All (3)" })).toHaveAttribute("aria-current", "page");
    expect(screen.getByText("3 tools")).toBeInTheDocument();

    const churn = screen.getByRole("article", { name: "Churn" });
    expect(churn).toHaveTextContent("Add-on");
    expect(churn).toHaveTextContent("Customers · churn · Forecast · version 1.1.0");
    expect(churn).toHaveTextContent("₹499.00 a month as an add-on");
    expect(churn).not.toHaveTextContent("primary tools");
    expect(within(churn).getByRole("link", { name: "Churn" })).toHaveAttribute("href", "/toolkit/tools/ref.churn");

    const revenue = screen.getByRole("article", { name: "Revenue by month" });
    expect(revenue).toHaveTextContent("In your toolkit"); // the toolkit before the assessment's Locked
    expect(revenue).toHaveTextContent("Shows key figures and figures over time.");
    expect(revenue).toHaveTextContent("No add-on price set · can be one of your plan's primary tools");

    expect(screen.getByRole("article", { name: "Footfall" })).toHaveTextContent("Not assessed yet");
    expect(screen.queryByRole("button", { name: /Activate/ })).toBeNull(); // T-02 lists; T-01 and T-03 activate
  });

  it("keeps the search in each category's link and marks the category chosen", () => {
    render(
      <MarketplaceView
        list={{ ...LIST, items: [offered()] }}
        filters={{ q: "revenue", category: "finance.revenue" }}
        items={[]}
        activations={[]}
        addonsFree
      />,
    );
    const nav = screen.getByRole("navigation", { name: "Categories" });
    expect(within(nav).getByRole("link", { name: "Finance (1)" })).toHaveAttribute("aria-current", "page");
    expect(within(nav).getByRole("link", { name: "Finance (1)" })).toHaveAttribute(
      "href",
      "/toolkit/marketplace?q=revenue&category=finance",
    );
    expect(within(nav).getByRole("link", { name: "All (3)" })).toHaveAttribute("href", "/toolkit/marketplace?q=revenue");
    expect(screen.getByText("1 tool in Finance · revenue matching “revenue”")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Clear" })).toHaveAttribute("href", "/toolkit/marketplace");
    expect(screen.getByRole("article", { name: "Revenue by month" })).toHaveTextContent("Free as an add-on for now");
  });

  it("says when nothing matches, and when nothing is offered", () => {
    const { unmount } = render(
      <MarketplaceView list={{ ...LIST, items: [] }} filters={{ q: "zzz", category: null }} items={[]} activations={[]} addonsFree />,
    );
    expect(screen.getByText("No tools match")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Show every tool" })).toHaveAttribute("href", "/toolkit/marketplace");
    unmount();
    render(<MarketplaceView list={{ items: [], categories: [] }} filters={{ q: "", category: null }} items={[]} activations={[]} addonsFree />);
    expect(screen.getByText("No tools are offered yet.")).toBeInTheDocument();
    expect(screen.queryByRole("link", { name: "Show every tool" })).toBeNull();
  });

  it("shows a tool's words as text", () => {
    const odd = offered({ name: "<img src=x onerror=alert(1)>", description: "<b>bold</b>" });
    const { container } = render(
      <MarketplaceView list={{ ...LIST, items: [odd] }} filters={{ q: "", category: null }} items={[]} activations={[]} addonsFree />,
    );
    expect(container.querySelector("img")).toBeNull();
    expect(container.querySelector("b")).toBeNull();
    expect(screen.getByText("<b>bold</b>")).toBeInTheDocument();
  });
});

describe("T-03 tool detail", () => {
  const run: ToolRunSummary = {
    id: "run_" + "a".repeat(32),
    tool_id: "ref.revenue_by_month",
    version: "1.1.0",
    status: "succeeded",
    attempt: 1,
    trigger: "manual",
    triggered_by: null,
    requested_at: new Date().toISOString(),
    started_at: null,
    finished_at: null,
    progress_pct: null,
    result_status: "ok",
    seconds: 3,
  };

  function view(props: Partial<Parameters<typeof ToolDetailView>[0]> = {}) {
    return render(
      <ToolDetailView
        tool={detail()}
        item={item()}
        toolkit={kit()}
        canManage
        latestRun={undefined}
        activate={vi.fn()}
        assess={vi.fn()}
        {...props}
      />,
    );
  }

  it("marks what it needs against the latest assessment, and what would unlock it", () => {
    view();
    const needs = screen.getByRole("list", { name: "What Revenue by month needs" });
    expect(within(needs).getAllByRole("listitem").map((li) => li.textContent)).toEqual([
      "✓Met: invoice data",
      "✗Missing: at least 3 months of invoice data",
    ]);
    expect(screen.getByText("Against your data and profile at the latest assessment.")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Assess again" })).toBeNull();
    expect(screen.getByRole("list", { name: "What unlocks Revenue by month" })).toHaveTextContent("Data from Tally Prime.");
    expect(screen.getByRole("link", { name: "Upload an export to unlock it" })).toHaveAttribute("href", "/sources/upload");
    expect(screen.getByText("Locked: it needs at least 3 months of invoice data.")).toBeInTheDocument();
    expect(screen.getByText("80% relevant")).toBeInTheDocument();
    expect(screen.getByText("A sample of its output is not available yet.")).toBeInTheDocument();
  });

  it("leaves them unmarked when the assessment read another version, and offers to assess again", () => {
    view({ item: item({ version: "1.0.0" }) });
    expect(screen.getByText("The latest assessment read version 1.0.0; this is version 1.1.0.")).toBeInTheDocument();
    const needs = screen.getByRole("list", { name: "What Revenue by month needs" });
    expect(within(needs).getAllByRole("listitem").map((li) => li.textContent)).toEqual([
      "•invoice data",
      "•at least 3 months of invoice data",
    ]);
    expect(screen.getByText("Assess again to see which of these your data has.")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Assess again" })).toBeInTheDocument();
  });

  it("says when the business has not been assessed for it, or when it needs nothing", () => {
    view({ item: undefined, tool: detail({ requirements: [] }) });
    expect(screen.getByText("Not assessed yet")).toBeInTheDocument();
    expect(screen.getByText(/has not been assessed for this tool yet/)).toBeInTheDocument();
    expect(screen.getByText("It needs no data in particular.")).toBeInTheDocument();
    expect(screen.queryAllByRole("button")).toEqual([]);
  });

  it("activates as T-01 would, for people who manage tools", async () => {
    const activate = vi.fn().mockResolvedValue({ ok: true, message: "Revenue by month is in your toolkit, version 1.1.0." });
    const secondary = item({ status: "secondary", eligible: true, requirements: [{ index: 0, held: true }, { index: 1, held: true }] });
    const { unmount } = view({ item: secondary, toolkit: kit({ addons_free: true }), activate });
    fireEvent.click(screen.getByRole("button", { name: "Activate add-on" }));
    await waitFor(() => expect(screen.getByRole("status")).toHaveTextContent("is in your toolkit"));
    expect(activate).toHaveBeenCalledWith("ref.revenue_by_month");
    unmount();

    view({ item: secondary, canManage: false });
    expect(screen.queryAllByRole("button")).toEqual([]);
  });

  it("shows an activated tool, its latest run and the facts about it", () => {
    const { container } = view({
      item: item({ status: "primary", eligible: true }),
      toolkit: kit({ items: [activation()] }),
      latestRun: run,
    });
    expect(screen.getAllByText("In your toolkit").length).toBeGreaterThan(0);
    expect(screen.getByRole("link", { name: "See its latest run" })).toHaveAttribute(
      "href",
      `/toolkit/tools/ref.revenue_by_month/runs/${run.id}`,
    );
    expect(screen.getByText(/\(succeeded, /)).toBeInTheDocument();
    const facts = container.querySelector("dl");
    expect(facts).toHaveTextContent("Version1.1.0");
    expect(facts).toHaveTextContent("KindAnalysis");
    expect(facts).toHaveTextContent("PriceNo add-on price set");
    expect(facts).toHaveTextContent("Readsinvoice, payment");
    expect(facts).toHaveTextContent("RunsRuns on its own on a schedule once activated");
    expect(screen.getByText("Key figures and figures over time.")).toBeInTheDocument();
  });
});
