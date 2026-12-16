import type { ToolActivation, ToolActivationList, ToolRunSummary } from "@dcs/api-client";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

const push = vi.fn();
vi.mock("next/navigation", () => ({ useRouter: () => ({ refresh: vi.fn(), push }) }));

const { MyToolsView } = await import("./toolkit/my-tools-view");

const MONTHS = { type: "object", properties: { months: { type: "integer", default: 12, minimum: 1, maximum: 60 } } };
const RUN_HREF = `/toolkit/tools/ref.revenue_by_month/runs/run_${"b".repeat(32)}`;

function activation(extra: Partial<ToolActivation> = {}): ToolActivation {
  return {
    tool_id: "ref.revenue_by_month",
    name: "Revenue by month",
    category: "finance.revenue",
    tier: "PRIMARY",
    status: "active",
    pinned_version: "1.1",
    version: "1.1.2",
    recommendation_version: 2,
    activated_at: "2026-12-15T09:00:00Z",
    updated_at: "2026-12-15T09:00:00Z",
    params_schema: MONTHS,
    schedule_default: "0 6 * * *",
    schedule: { kind: "default", cron: "0 6 * * *", timezone: "Asia/Kolkata", blocked: null },
    ...extra,
  };
}

const ECHO = activation({
  tool_id: "ref.echo",
  name: "Echo",
  tier: "ADDON",
  pinned_version: "0.1",
  version: "0.1.0",
  params_schema: {},
  schedule_default: null,
  schedule: { kind: "default", cron: null, timezone: "Asia/Kolkata", blocked: null },
});

function kit(items: ToolActivation[], extra: Partial<ToolActivationList> = {}): ToolActivationList {
  return { items, primary_cap: 5, primary_used: 1, addons_free: true, sandbox_minutes_month: 2.5, sandbox_minutes_quota: 3000, ...extra };
}

const LAST: ToolRunSummary = {
  id: `run_${"a".repeat(32)}`,
  tool_id: "ref.revenue_by_month",
  version: "1.1.2",
  status: "succeeded",
  attempt: 1,
  trigger: "manual",
  triggered_by: null,
  requested_at: new Date().toISOString(),
  started_at: null,
  finished_at: null,
  progress_pct: null,
  result_status: "ok",
  seconds: 4,
};

function view(props: Partial<Parameters<typeof MyToolsView>[0]> = {}) {
  return render(
    <MyToolsView
      toolkit={kit([activation(), ECHO])}
      lastRuns={{ "ref.revenue_by_month": LAST, "ref.echo": undefined }}
      canRun
      canManage
      run={vi.fn()}
      setStatus={vi.fn()}
      setSchedule={vi.fn()}
      {...props}
    />,
  );
}

afterEach(() => push.mockReset());

describe("T-04 my tools", () => {
  it("lists the toolkit with each tool's tier, version, schedule and last run", () => {
    view();
    expect(
      screen.getByText("2 tools · 1 of 5 primary tools activated · 2.5 of 3000 sandbox minutes used this month (UTC)"),
    ).toBeInTheDocument();
    expect(screen.queryByRole("status")).toBeNull(); // well under the quota: no notice
    const revenue = screen.getByRole("article", { name: "Revenue by month" });
    expect(revenue).toHaveTextContent("Primary");
    expect(revenue).toHaveTextContent("Version 1.1.2 · kept to 1.1");
    expect(revenue).toHaveTextContent("Every day at 06:00 (Asia/Kolkata), the tool's own schedule.");
    expect(within(revenue).getByRole("link", { name: "Last run" })).toHaveAttribute(
      "href",
      `/toolkit/tools/ref.revenue_by_month/runs/${LAST.id}`,
    );
    expect(revenue).toHaveTextContent(/succeeded, /);
    expect(within(revenue).getByRole("link", { name: "Revenue by month" })).toHaveAttribute(
      "href",
      "/toolkit/tools/ref.revenue_by_month",
    );
    const echo = screen.getByRole("article", { name: "Echo" });
    expect(echo).toHaveTextContent("Add-on");
    expect(echo).toHaveTextContent("Runs only when someone starts it.");
    expect(echo).toHaveTextContent("No runs yet.");
  });

  it("offers each person what they may do", () => {
    const { unmount } = view({ canRun: false, canManage: false, lastRuns: null });
    expect(screen.queryAllByRole("button")).toEqual([]);
    expect(screen.queryByText("No runs yet.")).toBeNull(); // runs are not shown without tools:run
    unmount();
    view({ canManage: false });
    expect(screen.getAllByRole("button").map((b) => b.textContent)).toEqual(["Run now…", "Run now"]);
  });

  it("sets a tool's schedule from a few choices", async () => {
    const setSchedule = vi
      .fn()
      .mockResolvedValue({ ok: true, message: "Revenue by month: Every Monday at 07:30 (Asia/Kolkata), your schedule." });
    view({ toolkit: kit([activation()]), setSchedule });
    fireEvent.click(screen.getByRole("button", { name: "Schedule…" }));
    const form = screen.getByRole("form", { name: "Schedule Revenue by month" });
    expect(within(form).getByRole("radio", { name: /The tool's own schedule/ })).toBeChecked();
    expect(form).toHaveTextContent("Every day at 06:00");
    fireEvent.click(within(form).getByRole("radio", { name: "My schedule" }));
    fireEvent.change(within(form).getByLabelText("Repeats"), { target: { value: "weekly" } });
    expect(within(form).getByLabelText("On")).toHaveValue("1"); // Monday
    fireEvent.change(within(form).getByLabelText("At"), { target: { value: "07:30" } });
    expect(form).toHaveTextContent("Every Monday at 07:30, in Asia/Kolkata. At most once an hour.");
    fireEvent.click(within(form).getByRole("button", { name: "Save" }));
    await waitFor(() => expect(screen.getByRole("status")).toHaveTextContent("Every Monday at 07:30"));
    expect(setSchedule).toHaveBeenCalledWith("ref.revenue_by_month", { kind: "custom", cron: "30 7 * * 1" });
    expect(screen.queryByRole("form", { name: "Schedule Revenue by month" })).toBeNull(); // closed once saved
  });

  it("checks a cron of one's own before asking, and shows the API's refusal", async () => {
    const setSchedule = vi
      .fn()
      .mockResolvedValueOnce({ ok: false, error: "The tool's schedule cannot be changed now." })
      .mockResolvedValueOnce({ ok: true, message: "Revenue by month: No scheduled runs: it runs when someone starts it." });
    view({ toolkit: kit([activation()]), setSchedule });
    fireEvent.click(screen.getByRole("button", { name: "Schedule…" }));
    const form = screen.getByRole("form", { name: "Schedule Revenue by month" });
    fireEvent.click(within(form).getByRole("radio", { name: "My schedule" }));
    fireEvent.change(within(form).getByLabelText("Repeats"), { target: { value: "cron" } });
    const cron = within(form).getByLabelText(/^Cron/);
    fireEvent.change(cron, { target: { value: "*/5 * * * *" } });
    fireEvent.click(within(form).getByRole("button", { name: "Save" }));
    expect(within(form).getByRole("alert")).toHaveTextContent("A schedule runs at most once an hour");
    expect(setSchedule).not.toHaveBeenCalled();

    fireEvent.change(cron, { target: { value: "0  6 * * *" } });
    fireEvent.click(within(form).getByRole("button", { name: "Save" }));
    await waitFor(() => expect(within(form).getByRole("alert")).toHaveTextContent("cannot be changed now"));
    expect(setSchedule).toHaveBeenLastCalledWith("ref.revenue_by_month", { kind: "custom", cron: "0 6 * * *" });

    fireEvent.click(within(form).getByRole("radio", { name: "No scheduled runs" }));
    fireEvent.click(within(form).getByRole("button", { name: "Save" }));
    await waitFor(() => expect(setSchedule).toHaveBeenLastCalledWith("ref.revenue_by_month", { kind: "off" }));
  });

  it("opens an organisation's own schedule as it was built", () => {
    const monthly = activation({ schedule: { kind: "custom", cron: "15 2 1 * *", timezone: "UTC", blocked: null } });
    view({ toolkit: kit([monthly]) });
    const card = screen.getByRole("article", { name: "Revenue by month" });
    expect(card).toHaveTextContent("On day 1 of every month at 02:15 (UTC), your schedule.");
    fireEvent.click(within(card).getByRole("button", { name: "Schedule…" }));
    expect(within(card).getByRole("radio", { name: "My schedule" })).toBeChecked();
    expect(within(card).getByLabelText("Repeats")).toHaveValue("monthly");
    expect(within(card).getByLabelText("On day")).toHaveValue("1");
    expect(within(card).getByLabelText("At")).toHaveValue("02:15");
  });

  it("says why a schedule waits", () => {
    const needs = activation({
      schedule: { kind: "default", cron: "0 6 * * *", timezone: "UTC", blocked: "needs_params" },
    });
    view({ toolkit: kit([needs]), canManage: false });
    expect(screen.getByRole("article", { name: "Revenue by month" })).toHaveTextContent(
      "Scheduled runs wait: this version needs parameters, which a scheduled run cannot give.",
    );
    expect(screen.queryByRole("button", { name: "Schedule…" })).toBeNull(); // tools:manage only
  });

  it("warns as the month's sandbox minutes run out", () => {
    const { unmount } = view({ toolkit: kit([activation()], { sandbox_minutes_month: 2400 }) });
    expect(screen.getByText(/2400 of 3000 sandbox minutes used this month/)).toBeInTheDocument();
    expect(screen.getByRole("status")).toHaveTextContent("most of this month's sandbox minutes");
    unmount();
    view({ toolkit: kit([activation()], { sandbox_minutes_month: 3000.4 }) });
    expect(screen.getByRole("alert")).toHaveTextContent("new runs, scheduled ones too, are refused until the month ends");
  });

  it("says when the toolkit is empty", () => {
    view({ toolkit: kit([]) });
    expect(screen.getByText("No tools yet")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "See what is recommended" })).toHaveAttribute("href", "/toolkit/recommendation");
    expect(screen.getByRole("link", { name: "Open the marketplace" })).toHaveAttribute("href", "/toolkit/marketplace");
  });

  it("runs a tool without parameters at once, and opens its run", async () => {
    const run = vi.fn().mockResolvedValue({ ok: true, href: RUN_HREF });
    view({ run });
    fireEvent.click(within(screen.getByRole("article", { name: "Echo" })).getByRole("button", { name: "Run now" }));
    await waitFor(() => expect(push).toHaveBeenCalledWith(RUN_HREF));
    expect(run).toHaveBeenCalledWith("ref.echo", {}, expect.stringMatching(/^[0-9a-f-]{36}$/));
  });

  it("runs a tool with the parameters its form read", async () => {
    const run = vi
      .fn()
      .mockResolvedValueOnce({ ok: false, error: "The tool is paused: resume it to run it." })
      .mockResolvedValueOnce({ ok: true, href: RUN_HREF });
    view({ run });
    const card = screen.getByRole("article", { name: "Revenue by month" });
    fireEvent.click(within(card).getByRole("button", { name: "Run now…" }));
    const form = within(card).getByRole("form", { name: "Run Revenue by month" });
    const months = within(form).getByLabelText("Months");
    expect(months).toHaveValue(12);

    fireEvent.change(months, { target: { value: "0" } });
    fireEvent.click(within(form).getByRole("button", { name: "Run" }));
    expect(within(form).getByText("At least 1.")).toBeInTheDocument();
    expect(months).toHaveAttribute("aria-invalid", "true");
    expect(run).not.toHaveBeenCalled();

    fireEvent.change(months, { target: { value: "24" } });
    fireEvent.click(within(form).getByRole("button", { name: "Run" }));
    await waitFor(() => expect(within(form).getByRole("alert")).toHaveTextContent("The tool is paused"));
    fireEvent.click(await within(form).findByRole("button", { name: "Run" }));
    await waitFor(() => expect(push).toHaveBeenCalledWith(RUN_HREF));
    expect(run.mock.calls.map((c) => c.slice(0, 2))).toEqual([
      ["ref.revenue_by_month", { months: 24 }],
      ["ref.revenue_by_month", { months: 24 }],
    ]);
    expect(run.mock.calls[0]?.[2]).not.toBe(run.mock.calls[1]?.[2]); // a refused run started nothing: a new key
  });

  it("asks for JSON when the schema is not a plain one", async () => {
    const run = vi.fn().mockResolvedValue({ ok: true, href: RUN_HREF });
    const tags = activation({
      params_schema: { type: "object", properties: { tags: { type: "array", default: ["a"] } } },
    });
    view({ toolkit: kit([tags]), run });
    fireEvent.click(screen.getByRole("button", { name: "Run now…" }));
    const box = screen.getByLabelText("Parameters (JSON)");
    expect(JSON.parse((box as HTMLTextAreaElement).value)).toEqual({ tags: ["a"] });
    fireEvent.change(box, { target: { value: "{" } });
    fireEvent.click(screen.getByRole("button", { name: "Run" }));
    expect(screen.getByText("The parameters are not valid JSON.")).toBeInTheDocument();
    fireEvent.change(box, { target: { value: '{"tags": ["b"]}' } });
    fireEvent.click(screen.getByRole("button", { name: "Run" }));
    await waitFor(() => expect(run).toHaveBeenCalledWith("ref.revenue_by_month", { tags: ["b"] }, expect.any(String)));
  });

  it("pauses and resumes", async () => {
    const setStatus = vi.fn().mockResolvedValue({ ok: true, message: "Revenue by month is paused: its runs wait until you resume it." });
    const { unmount } = view({ toolkit: kit([activation()]), setStatus });
    fireEvent.click(screen.getByRole("button", { name: "Pause" }));
    await waitFor(() => expect(screen.getByRole("status")).toHaveTextContent("is paused"));
    expect(setStatus).toHaveBeenCalledWith("ref.revenue_by_month", "paused");
    unmount();

    view({ toolkit: kit([activation({ status: "paused" })]), setStatus });
    const card = screen.getByRole("article", { name: "Revenue by month" });
    expect(card).toHaveTextContent("Paused");
    expect(card).toHaveTextContent("Resume it to run it.");
    expect(within(card).queryByRole("button", { name: /Run now/ })).toBeNull();
    fireEvent.click(within(card).getByRole("button", { name: "Resume" }));
    await waitFor(() => expect(setStatus).toHaveBeenLastCalledWith("ref.revenue_by_month", "active"));
  });

  it("cannot run a tool whose minor has no release left", () => {
    view({ toolkit: kit([activation({ version: null })]) });
    expect(screen.getByText(/No release of 1.1 is available/)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Run now/ })).toBeNull();
  });

  it("shows a schema's words as text", () => {
    const odd = activation({
      params_schema: {
        type: "object",
        properties: { x: { type: "string", title: "<img src=x onerror=alert(1)>", description: "<b>bold</b>" } },
      },
    });
    const { container } = view({ toolkit: kit([odd]) });
    fireEvent.click(screen.getByRole("button", { name: "Run now…" }));
    expect(container.querySelector("img")).toBeNull();
    expect(container.querySelector("b")).toBeNull();
    expect(screen.getByText("<b>bold</b>")).toBeInTheDocument();
  });
});
