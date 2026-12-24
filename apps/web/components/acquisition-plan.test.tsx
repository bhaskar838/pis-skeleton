import type { AcquisitionPlanItem, CatalogEntrySummary } from "@dcs/api-client";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import { PlanView } from "./onboarding/plan-view";
import { StatusTimeline } from "./onboarding/status-timeline";
import { ToolPicker } from "./onboarding/tool-picker";

const push = vi.fn();
vi.mock("next/navigation", () => ({ useRouter: () => ({ push, refresh: vi.fn() }) }));

function entry(extra: Partial<CatalogEntrySummary> = {}): CatalogEntrySummary {
  return {
    id: "zoho_books",
    display_name: "Zoho Books",
    categories: ["accounting"],
    deployment: "cloud",
    coverage: "FULL",
    connector: "zoho_books",
    database: null,
    bridge: null,
    verified: true,
    ...extra,
  };
}

function item(extra: Partial<AcquisitionPlanItem> = {}): AcquisitionPlanItem {
  return {
    id: "11111111-1111-4111-8111-111111111111",
    tool_label: "Razorpay",
    catalog_id: "razorpay",
    display_name: "Razorpay",
    match: "picked",
    suggestion: null,
    deployment: null,
    channel: "API",
    built: true,
    offered: "API",
    available: [extra.offered ?? "API"],
    complement: null,
    options: [],
    coverage: "FULL",
    missing: [],
    effort: "LOW",
    connector_id: "razorpay",
    recipe_id: null,
    guide_id: null,
    status: "planned",
    source_id: null,
    ...extra,
  };
}

describe("O-02, what do you use? (P4-T9b)", () => {
  it("searches by words or a category chip, adds what it finds once, and types what is not listed", async () => {
    const search = vi.fn().mockResolvedValue({
      ok: true,
      entries: [
        entry(),
        entry({
          id: "busy",
          display_name: "Busy",
          deployment: "hybrid",
          coverage: "NONE",
          connector: null,
        }),
      ],
    });
    const save = vi.fn().mockResolvedValue({ ok: true, items: [] });
    render(<ToolPicker initial={[]} search={search} save={save} canEdit />);
    fireEvent.change(screen.getByLabelText("Find a tool"), { target: { value: "zoho" } });
    fireEvent.click(screen.getByRole("button", { name: "Search" }));
    await waitFor(() => expect(search).toHaveBeenCalledWith("zoho", null));
    fireEvent.click(screen.getByRole("button", { name: "Accounting" }));
    await waitFor(() => expect(search).toHaveBeenLastCalledWith("zoho", "accounting"));
    expect(screen.getByRole("button", { name: "Accounting" })).toHaveAttribute("aria-pressed", "true");

    const found = await screen.findByRole("list", { name: "Found" });
    expect(found).toHaveTextContent("Accounting · Full API");
    fireEvent.click(within(found).getByRole("button", { name: "Add Zoho Books" }));
    expect(within(found).getByRole("button", { name: "Add Zoho Books" })).toBeDisabled();
    fireEvent.click(within(found).getByRole("button", { name: "Add Busy" }));

    fireEvent.change(screen.getByLabelText("Not listed? Type its name"), { target: { value: "Dukaan" } });
    fireEvent.click(screen.getByRole("button", { name: "Add it" }));
    expect(screen.getByLabelText("Not listed? Type its name")).toHaveValue("");
    fireEvent.change(screen.getByLabelText("Not listed? Type its name"), { target: { value: "dukaan" } });
    fireEvent.click(screen.getByRole("button", { name: "Add it" }));
    expect(screen.getByText("dukaan is already on the list.")).toBeInTheDocument();

    const mine = screen.getByRole("list", { name: "Your tools" });
    expect(within(mine).getAllByRole("listitem")).toHaveLength(3);
    // Zoho Books is a cloud app by the catalog: not asked; Busy (hybrid) and Dukaan (typed) are.
    expect(within(mine).getAllByRole("checkbox")).toHaveLength(2);
    fireEvent.click(within(mine).getAllByRole("checkbox")[1] as HTMLElement);

    fireEvent.click(screen.getByRole("button", { name: "Make my plan" }));
    await waitFor(() =>
      expect(save).toHaveBeenCalledWith([
        { name: "Zoho Books", catalog_id: "zoho_books", desktop: false, ask: false },
        { name: "Busy", catalog_id: "busy", desktop: false, ask: true },
        { name: "Dukaan", catalog_id: null, desktop: true, ask: true },
      ]),
    );
    await waitFor(() => expect(push).toHaveBeenCalledWith("/onboarding/plan"));
  });

  it("removes a tool, offers files alone, and leaves a viewer the list to read", () => {
    const { unmount } = render(
      <ToolPicker
        initial={[{ name: "Tally", catalog_id: null, desktop: true, ask: true }]}
        search={vi.fn()}
        save={vi.fn()}
        canEdit
      />,
    );
    expect(screen.getByRole("link", { name: "Upload files instead" })).toHaveAttribute(
      "href",
      "/sources/upload",
    );
    fireEvent.click(screen.getByRole("button", { name: "Remove Tally" }));
    expect(screen.getByRole("button", { name: "Make my plan" })).toBeDisabled();
    unmount();
    render(
      <ToolPicker
        initial={[{ name: "Tally", catalog_id: null, desktop: true, ask: true }]}
        search={vi.fn()}
        save={vi.fn()}
        canEdit={false}
      />,
    );
    expect(screen.getByRole("button", { name: "Make my plan" })).toBeDisabled();
    expect(screen.getByText("Only people who manage data sources can change the list.")).toBeInTheDocument();
  });

  it("shows the API's refusal", async () => {
    const save = vi.fn().mockResolvedValue({ ok: false, error: "List at most 30 tools." });
    render(
      <ToolPicker
        initial={[{ name: "Tally", catalog_id: null, desktop: false, ask: true }]}
        search={vi.fn()}
        save={save}
        canEdit
      />,
    );
    fireEvent.click(screen.getByRole("button", { name: "Make my plan" }));
    expect(await screen.findByText("List at most 30 tools.")).toBeInTheDocument();
  });
});

describe("O-03, the plan (P4-T9b)", () => {
  const dukaan = item({
    id: "22222222-2222-4222-8222-222222222222",
    tool_label: "Zoho Bks",
    catalog_id: null,
    display_name: null,
    match: "none",
    suggestion: { catalog_id: "zoho_books", display_name: "Zoho Books", by: "trigram" },
    channel: "FILE",
    offered: "FILE",
    options: ["BROWSER", "CONCIERGE"],
    coverage: null,
    effort: "HIGH",
    connector_id: null,
  });
  const tally = item({
    id: "33333333-3333-4333-8333-333333333333",
    tool_label: "Tally Prime",
    display_name: "Tally Prime",
    catalog_id: "tally_prime",
    channel: "BRIDGE",
    built: false,
    offered: "FILE",
    coverage: "NONE",
    connector_id: null,
    status: "skipped",
    effort: "MED",
  });

  it("draws each tool's channel, coverage, gaps, effort and what to do now", () => {
    const pay = item({ coverage: "PARTIAL", missing: ["payouts"], complement: "FILE", effort: "MED" });
    render(<PlanView items={[pay, dukaan, tally]} canEdit take={vi.fn()} mark={vi.fn()} />);
    expect(screen.getByText("0 of 2 tools done · 1 skipped")).toBeInTheDocument();
    const razorpay = screen.getByRole("article", { name: "Razorpay" });
    expect(razorpay).toHaveTextContent("Connect the app");
    expect(razorpay).toHaveTextContent("Partial API");
    expect(razorpay).toHaveTextContent("payouts (upload exports for these)");
    expect(razorpay).toHaveTextContent("Some setup");
    expect(within(razorpay).getByRole("link", { name: "Connect" })).toHaveAttribute(
      "href",
      "/sources/new/api/razorpay?plan=11111111-1111-4111-8111-111111111111",
    );
    const bks = screen.getByRole("article", { name: "Zoho Bks" });
    expect(bks).toHaveTextContent("Did you mean Zoho Books?");
    expect(bks).toHaveTextContent("Browser recipe, The DCS team helps");
    expect(within(bks).getByRole("link", { name: "Upload exports" })).toHaveAttribute(
      "href",
      "/sources/upload",
    );
    expect(within(bks).getByRole("button", { name: "Mark done" })).toBeInTheDocument();
    const t = screen.getByRole("article", { name: "Tally Prime" });
    expect(t).toHaveTextContent("DCS Bridge: not available yet; upload exports meanwhile");
    expect(t).toHaveTextContent("Skipped");
    expect(within(t).getByRole("button", { name: "Put back" })).toBeInTheDocument();
  });

  it("sends Tally's owner to DCS Bridge, or to uploads done by hand (P5-T9)", () => {
    const ready = {
      ...tally,
      status: "planned",
      built: true,
      offered: "BRIDGE",
      available: ["BRIDGE", "FILE"],
      options: ["FILE"],
    } as const;
    const { unmount } = render(
      <PlanView items={[{ ...ready, available: [...ready.available], options: [...ready.options] }]} canEdit take={vi.fn()} mark={vi.fn()} />,
    );
    const t = screen.getByRole("article", { name: "Tally Prime" });
    expect(within(t).getByRole("link", { name: "Set up DCS Bridge" })).toHaveAttribute(
      "href",
      `/sources/bridge?plan=${tally.id}`,
    );
    expect(within(t).getByRole("link", { name: "Upload exports" })).toHaveAttribute("href", "/sources/upload");
    expect(within(t).getByRole("button", { name: "Mark done" })).toBeInTheDocument();
    unmount();
    render(
      <PlanView
        items={[{ ...ready, available: [...ready.available], options: [...ready.options] }]}
        canEdit={false}
        take={vi.fn()}
        mark={vi.fn()}
      />,
    );
    expect(screen.getByText("Upload exports")).toBeInTheDocument(); // said, and no link to follow
    expect(screen.queryByRole("link", { name: "Upload exports" })).toBeNull();
  });

  it("takes a suggestion and ticks the checklist through the API, drawing its answer", async () => {
    const take = vi.fn().mockResolvedValue({
      ok: true,
      items: [
        item({
          id: dukaan.id,
          tool_label: "Zoho Bks",
          display_name: "Zoho Books",
          catalog_id: "zoho_books",
        }),
      ],
    });
    const mark = vi.fn().mockResolvedValue({
      ok: true,
      items: [item({ status: "connected", source_id: "44444444-4444-4444-8444-444444444444" })],
    });
    const { unmount } = render(<PlanView items={[dukaan]} canEdit take={take} mark={mark} />);
    fireEvent.click(screen.getByRole("button", { name: "Yes, it is" }));
    await waitFor(() => expect(take).toHaveBeenCalledWith(dukaan.id));
    expect(await screen.findByRole("article", { name: "Zoho Books" })).toBeInTheDocument();
    unmount();
    render(<PlanView items={[item()]} canEdit take={take} mark={mark} />);
    fireEvent.click(screen.getByRole("button", { name: "Skip for now" }));
    await waitFor(() => expect(mark).toHaveBeenCalledWith(item().id, "skipped"));
    expect(await screen.findByText("1 of 1 tool done")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Open the source" })).toHaveAttribute(
      "href",
      "/sources/44444444-4444-4444-8444-444444444444",
    );
  });

  it("asks for the list when there is no plan, and gives a viewer no controls", () => {
    const { unmount } = render(<PlanView items={[]} canEdit take={vi.fn()} mark={vi.fn()} />);
    expect(screen.getByRole("link", { name: "List your tools" })).toHaveAttribute(
      "href",
      "/onboarding/tools",
    );
    unmount();
    render(<PlanView items={[item()]} canEdit={false} take={vi.fn()} mark={vi.fn()} />);
    expect(screen.queryByRole("button")).toBeNull();
    expect(screen.queryByRole("link", { name: "Connect" })).toBeNull();
  });
});

describe("O-05, the onboarding status (P4-T9d)", () => {
  it("draws each stage with its state in words and a link where there is one", () => {
    render(
      <StatusTimeline
        stages={[
          {
            key: "connected",
            label: "Connected",
            state: "done",
            detail: "2 sources connected",
            href: "/sources",
          },
          {
            key: "mapping",
            label: "Mapping",
            state: "needs_you",
            detail: "Needs you: 3",
            href: "/studio/reviews",
          },
          {
            key: "readiness",
            label: "Readiness",
            state: "hidden",
            detail: "Your role does not show this step",
            href: "/studio/readiness",
          },
          {
            key: "toolkit",
            label: "Toolkit ready",
            state: "waiting",
            detail: "Assessed once your data is ready",
          },
        ]}
      />,
    );
    const list = screen.getByRole("list", { name: "Onboarding progress" });
    const items = within(list).getAllByRole("listitem");
    expect(items.map((li) => li.getAttribute("aria-label"))).toEqual([
      "Connected",
      "Mapping",
      "Readiness",
      "Toolkit ready",
    ]);
    expect(items[0]).toHaveTextContent("Done");
    expect(within(items[1] as HTMLElement).getByRole("link", { name: "Needs you: 3" })).toHaveAttribute(
      "href",
      "/studio/reviews",
    );
    expect(within(items[2] as HTMLElement).queryByRole("link")).toBeNull();
    expect(items[3]).toHaveTextContent("Not yet");
  });

  it("leads from the plan to the progress", () => {
    render(<PlanView items={[item()]} canEdit take={vi.fn()} mark={vi.fn()} />);
    expect(screen.getByRole("link", { name: "Follow progress" })).toHaveAttribute(
      "href",
      "/onboarding/status",
    );
  });
});
