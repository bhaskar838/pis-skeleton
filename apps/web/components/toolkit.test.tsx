import type { ToolRunDetail } from "@dcs/api-client";
import { act, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

const refresh = vi.fn();
vi.mock("next/navigation", () => ({ useRouter: () => ({ refresh, push: vi.fn() }) }));

const { KeptFiles, Proposals, RunHistory, RunLog, RunSummary } = await import("./toolkit/run-view");
const { PollRefresh, POLL_MS } = await import("./toolkit/poll-refresh");
const { LiveRun, RUN_EVENT } = await import("./toolkit/live-run");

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

class FakeSocket {
  static last: FakeSocket | undefined;
  onopen: (() => void) | null = null;
  onmessage: ((m: { data: string }) => void) | null = null;
  onclose: (() => void) | null = null;
  constructor(public url: string) {
    FakeSocket.last = this;
  }
  send() {
    /* auth frame */
  }
  close() {
    /* closed on unmount */
  }
}

function opened(): FakeSocket {
  if (!FakeSocket.last) throw new Error("no socket was opened");
  return FakeSocket.last;
}

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
  refresh.mockClear();
});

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
          runId={RUN}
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
              approvals: 0,
              approvals_needed: 1,
              decisions: [],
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
    expect(screen.getByRole("cell", { name: "revenue.csv" })).toBeInTheDocument();
    expect(screen.getByText("1,200 bytes")).toBeInTheDocument();
    expect(screen.getByText("Chase late payers")).toBeInTheDocument();
    expect(screen.getByText(/never carried out on their own/)).toBeInTheDocument();
    const links = screen.getAllByRole("link");
    expect(links.map((a) => a.getAttribute("href"))).toEqual([
      `/api/tool-runs/${RUN}/files/t`,
      `/toolkit/tools/ref.revenue_by_month/runs/run_${"c".repeat(32)}`,
    ]);
    expect(screen.getByRole("link", { name: "Download revenue.csv" })).toHaveAttribute("download", "revenue.csv");
    expect(screen.queryByText(/could not be kept/)).toBeNull();
    expect(screen.getByText("Failed")).toBeInTheDocument();
    render(<><KeptFiles runId={RUN} artifacts={[]} /><Proposals proposals={[]} /></>);
  });

  it("offers no download for a file that could not be stored, and says so", () => {
    render(
      <KeptFiles
        runId={RUN}
        artifacts={[{ key: "card", kind: "model_card", file: "card.json", title: "Model card", bytes: 10, sha256: null, downloadable: false }]}
      />,
    );
    expect(screen.getByText("Model card")).toBeInTheDocument();
    expect(screen.queryByRole("link")).toBeNull();
    expect(screen.getByText(/could not be kept/)).toBeInTheDocument();
  });

  it("shows the latest attempt's log lines as text, with what was not kept", () => {
    const { unmount } = render(
      <RunLog
        logs={{
          attempt: 2,
          dropped: 7,
          lines: [
            { seq: 0, level: "info", msg: "reading invoices", logged_at: "2026-12-12T09:00:01Z" },
            { seq: 1, level: "error", msg: "<b>no rows</b>", logged_at: "2026-12-12T09:00:02Z" },
          ],
        }}
      />,
    );
    expect(screen.getByText(/during attempt 2/)).toBeInTheDocument();
    expect(screen.getByText("reading invoices")).toBeInTheDocument();
    expect(screen.getByText("<b>no rows</b>")).toBeInTheDocument();
    expect(screen.getByText("09:00:02")).toHaveAttribute("dateTime", "2026-12-12T09:00:02Z");
    expect(screen.getByText("error")).toBeInTheDocument();
    expect(screen.getByText(/7 more lines were not kept: an attempt keeps its first 2/)).toBeInTheDocument();
    unmount();
    render(<RunLog logs={{ attempt: 1, dropped: 0, lines: [] }} />);
    expect(screen.getByText("The tool wrote no log lines.")).toBeInTheDocument();
    expect(screen.queryByText(/not kept/)).toBeNull();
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

  it("polls without a realtime URL", () => {
    vi.useFakeTimers();
    render(<LiveRun orgId="org-1" runId={RUN} />);
    act(() => vi.advanceTimersByTime(POLL_MS));
    expect(refresh).toHaveBeenCalledTimes(1);
  });

  it("follows the run's own events once subscribed, and polls again while the socket is down", async () => {
    vi.stubGlobal("WebSocket", FakeSocket);
    vi.stubGlobal("fetch", vi.fn(async () => ({ ok: true, json: async () => ({ token: "jwt" }) })));
    FakeSocket.last = undefined;
    render(<LiveRun orgId="org-1" runId={RUN} realtimeUrl="ws://rt.test/v1/events" everyMs={40} />);
    await waitFor(() => expect(refresh).toHaveBeenCalled()); // polling until the subscription starts
    await waitFor(() => expect(FakeSocket.last).toBeDefined());
    const socket = opened();
    const send = (e: Record<string, unknown>) => act(() => socket.onmessage?.({ data: JSON.stringify(e) }));
    send({ type: "ready", org_id: "org-1" });
    refresh.mockClear();
    await new Promise((r) => setTimeout(r, 120));
    expect(refresh).not.toHaveBeenCalled(); // subscribed: no polling
    send({ type: RUN_EVENT, run_id: "run_" + "d".repeat(32), status: "running", progress_pct: 50 });
    send({ type: "dataset.profiled", run_id: RUN });
    expect(refresh).not.toHaveBeenCalled();
    send({ type: RUN_EVENT, run_id: RUN, tool_id: "ref.revenue_by_month", status: "running", progress_pct: 50 });
    expect(refresh).toHaveBeenCalledTimes(1);
    act(() => socket.onclose?.());
    await waitFor(() => expect(refresh.mock.calls.length).toBeGreaterThan(1)); // polling again
  });
});
