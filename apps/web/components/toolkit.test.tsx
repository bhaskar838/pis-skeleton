import type { ToolRunDetail } from "@dcs/api-client";
import { act, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

const refresh = vi.fn();
vi.mock("next/navigation", () => ({ useRouter: () => ({ refresh, push: vi.fn() }) }));

const { KeptFiles, Proposals, RunHistory, RunSummary } = await import("./toolkit/run-view");
const { PollRefresh, POLL_MS } = await import("./toolkit/poll-refresh");

const RUN = "run_" + "a".repeat(32);

function run(extra: Partial<ToolRunDetail> = {}): ToolRunDetail {
  return {
    id: RUN,
    tool_id: "ref.revenue_by_month",
    version: "0.1.0",
    status: "succeeded",
    failure: null,
    attempt: 1,
    progress_pct: 100,
    progress_msg: null,
    result_status: "ok",
    trigger: "manual",
    triggered_by: "user:1",
    requested_at: "2026-12-12T09:00:00Z",
    started_at: "2026-12-12T09:00:01Z",
    finished_at: "2026-12-12T09:00:03Z",
    seconds: 2.4,
    params: { months: 6 },
    limits: {},
    image_digest: "sha256:" + "b".repeat(64),
    drp_snapshot_id: null,
    exit_code: 0,
    rejected_lines: 0,
    result_message: null,
    insights: [],
    artifacts: [],
    action_proposals: [],
    ...extra,
  };
}

afterEach(() => vi.useRealTimers());

describe("T-05 run summary", () => {
  it("shows a finished run's facts and parameters", () => {
    render(<RunSummary run={run()} />);
    expect(screen.getByText("Succeeded")).toBeInTheDocument();
    expect(screen.getByText("0.1.0")).toBeInTheDocument();
    expect(screen.getByText("2.4 s")).toBeInTheDocument();
    expect(screen.getByText("months")).toBeInTheDocument();
    expect(screen.queryByRole("progressbar")).toBeNull();
  });

  it("follows a running run, quoting the tool's own progress message", () => {
    render(<RunSummary run={run({ status: "running", progress_pct: 40, progress_msg: "<b>reading</b>", params: {} })} />);
    expect(screen.getByRole("progressbar")).toHaveAttribute("aria-valuenow", "40");
    expect(screen.getByText(/“<b>reading<\/b>”/)).toBeInTheDocument(); // text, not markup
    expect(screen.getByText(/default parameters/)).toBeInTheDocument();
  });

  it("explains a failure by its reason code and a run that needs data by the tool's message", () => {
    const { unmount } = render(<RunSummary run={run({ status: "timed_out", failure: "timeout" })} />);
    expect(screen.getByRole("alert")).toHaveTextContent(/time limit/);
    unmount();
    render(<RunSummary run={run({ status: "needs_data", result_message: "Needs a month of invoices." })} />);
    expect(screen.getByText("Needs more data")).toBeInTheDocument();
    expect(screen.getByText("“Needs a month of invoices.”")).toBeInTheDocument();
  });

  it("lists kept files, open proposals and the tool's other runs", () => {
    render(
      <>
        <KeptFiles
          artifacts={[{ key: "t", kind: "csv", file: "revenue.csv", title: null, bytes: 1200, sha256: null, downloadable: true }]}
        />
        <Proposals
          proposals={[
            {
              id: "4b1f6c2e-9a0d-4e7b-8c55-1f2e3d4c5b6a",
              key: "chase",
              title: "Chase late payers",
              governance_level: 1,
              status: "open",
              proposal: {},
              created_at: "2026-12-12T09:00:03Z",
              decided_at: null,
            },
          ]}
        />
        <RunHistory
          toolId="ref.revenue_by_month"
          current={RUN}
          runs={[run(), { ...run(), id: "run_" + "c".repeat(32), status: "failed" }]}
        />
      </>,
    );
    expect(screen.getByText("revenue.csv")).toBeInTheDocument();
    expect(screen.getByText("1,200 bytes")).toBeInTheDocument();
    expect(screen.getByText("Chase late payers")).toBeInTheDocument();
    expect(screen.getByText(/never carried out on their own/)).toBeInTheDocument();
    const links = screen.getAllByRole("link");
    expect(links.map((a) => a.getAttribute("href"))).toEqual([`/toolkit/tools/ref.revenue_by_month/runs/run_${"c".repeat(32)}`]);
    expect(screen.getByText("Failed")).toBeInTheDocument();
    render(<><KeptFiles artifacts={[]} /><Proposals proposals={[]} /></>);
  });

  it("refreshes the page while it is shown, and stops when it is gone", () => {
    vi.useFakeTimers();
    const { unmount } = render(<PollRefresh />);
    act(() => vi.advanceTimersByTime(POLL_MS * 2));
    expect(refresh).toHaveBeenCalledTimes(2);
    unmount();
    act(() => vi.advanceTimersByTime(POLL_MS * 2));
    expect(refresh).toHaveBeenCalledTimes(2);
  });
});
