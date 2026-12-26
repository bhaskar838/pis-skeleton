import type { ColumnProfile, DatasetProfile, DatasetRow, DatasetRowPage } from "@dcs/api-client";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const refresh = vi.fn();
vi.mock("next/navigation", () => ({ useRouter: () => ({ refresh }), usePathname: () => "/studio/datasets" }));

const { DatasetExplorer, ROW_HEIGHT } = await import("./datasets/explorer");
const { ProfilePanel, columnRange, day, frequentValues, historyText, keyText, linkText } = await import("./datasets/profile-panel");
const { LiveRefresh } = await import("./shell/live");

function rows(from: number, to: number, width = 2): DatasetRow[] {
  return Array.from({ length: to - from + 1 }, (_, i) => {
    const n = from + i;
    const values: (string | null)[] = Array.from({ length: width }, (_, c) => `r${n}c${c}`);
    return { row_number: n, locator: `line=${n + 1}`, values };
  });
}

function page(list: DatasetRow[], next: number | null, total: number, columns = ["order_date", "amount"]): DatasetRowPage {
  return { columns, rows: list, next_cursor: next, total };
}

function at<T>(items: T[], index: number): T {
  const item = items[index];
  if (item === undefined) throw new Error(`no item at ${index}`);
  return item;
}

function respond(body: unknown, ok = true) {
  return vi.fn(async (_url: string) => ({ ok, status: ok ? 200 : 409, json: async () => body }));
}

const columns = [
  { name: "order_date", original: "Order Date" },
  { name: "amount", original: null },
];

afterEach(() => {
  vi.unstubAllGlobals();
});
beforeEach(() => refresh.mockClear());

describe("dataset explorer", () => {
  it("shows original headers, inferred types and only the rows in view", () => {
    render(
      <DatasetExplorer datasetId="d1" columns={columns} types={{ order_date: "date" }} total={500} initial={page(rows(1, 500), null, 500)} />,
    );
    const grid = screen.getByRole("table", { name: "Dataset rows" });
    expect(within(grid).getByText("Order Date")).toBeInTheDocument();
    expect(within(grid).getByText("order_date")).toBeInTheDocument(); // stored name under the original header
    expect(within(grid).getByText("Date")).toBeInTheDocument();
    const rendered = within(grid).getAllByRole("row").length - 1;
    expect(rendered).toBeGreaterThan(10);
    expect(rendered).toBeLessThan(40); // windowed, not 500
    expect(screen.getByText("Rows 1–500 of 500 loaded")).toBeInTheDocument();
    const scroller = grid;
    Object.defineProperty(scroller, "scrollTop", { value: ROW_HEIGHT * 480, configurable: true });
    fireEvent.scroll(scroller);
    expect(within(grid).getByText("r490c1")).toBeInTheDocument();
    expect(within(grid).queryByText("r1c1")).not.toBeInTheDocument();
  });

  it("windows wide tables by column too", () => {
    const wide = Array.from({ length: 40 }, (_, i) => ({ name: `c${i}`, original: null }));
    render(<DatasetExplorer datasetId="d1" columns={wide} total={1} initial={page(rows(1, 1, 40), null, 1)} />);
    const headers = screen.getAllByRole("columnheader");
    expect(headers.length).toBeLessThan(15);
    expect(screen.queryByText("c39")).not.toBeInTheDocument();
  });

  it("tells null from empty and says where a cell came from", () => {
    const list: DatasetRow[] = [{ row_number: 1, locator: "sheet=Sales!A2:B2", values: ["", null] }, ...rows(2, 2)];
    render(<DatasetExplorer datasetId="d1" columns={columns} total={2} initial={page(list, null, 2)} />);
    const grid = screen.getByRole("table", { name: "Dataset rows" });
    fireEvent.click(within(grid).getByText("—"));
    let cell = screen.getByRole("region", { name: "Selected cell" });
    expect(within(cell).getByText("Sheet Sales, cells A2:B2")).toBeInTheDocument();
    expect(within(cell).getByText("No value")).toBeInTheDocument();
    const firstRow = at(within(grid).getAllByRole("row"), 1);
    fireEvent.click(at(within(firstRow).getAllByRole("button"), 0));
    cell = screen.getByRole("region", { name: "Selected cell" });
    expect(within(cell).getByText("Empty text")).toBeInTheDocument();
    expect(within(cell).getByText(/stored as order_date/)).toBeInTheDocument();
    fireEvent.click(within(grid).getByText("r2c1"));
    expect(within(screen.getByRole("region", { name: "Selected cell" })).getByText("Line 3")).toBeInTheDocument();
  });

  it("loads the next page near the end and stops at the last row", async () => {
    const fetchRows = respond(page(rows(4, 5), null, 5));
    vi.stubGlobal("fetch", fetchRows);
    render(<DatasetExplorer datasetId="d1" columns={columns} total={5} initial={page(rows(1, 3), 3, 5)} />);
    expect(await screen.findByText("Rows 1–5 of 5 loaded")).toBeInTheDocument();
    expect(fetchRows).toHaveBeenCalledTimes(1);
    expect(fetchRows.mock.calls[0]?.[0]).toBe("/api/datasets/d1/rows?cursor=3&limit=500");
  });

  it("jumps to a row, refuses rows outside the table and offers a retry after a failure", async () => {
    // Row 800 onwards loads; the page after it fails.
    const fetchRows = vi.fn(async (url: string) =>
      url.includes("cursor=799")
        ? { ok: true, status: 200, json: async () => page(rows(800, 801), 801, 1000) }
        : { ok: false, status: 409, json: async () => ({ error: "Rows are not available for this dataset." }) },
    );
    vi.stubGlobal("fetch", fetchRows);
    render(<DatasetExplorer datasetId="d1" columns={columns} total={1000} initial={page(rows(1, 500), 500, 1000)} />);
    const box = screen.getByLabelText("Go to row");
    fireEvent.change(box, { target: { value: "5000" } });
    fireEvent.click(screen.getByRole("button", { name: "Go" }));
    expect(screen.getByText("Enter a row number from 1 to 1,000.")).toBeInTheDocument();
    fireEvent.change(box, { target: { value: "8x00" } });
    expect(box).toHaveValue("800");
    fireEvent.click(screen.getByRole("button", { name: "Go" }));
    expect(await screen.findByText("Rows 800–801 of 1,000 loaded")).toBeInTheDocument();
    expect(fetchRows.mock.calls[0]?.[0]).toBe("/api/datasets/d1/rows?cursor=799&limit=500");
    expect(await screen.findByText("Rows are not available for this dataset.")).toBeInTheDocument();
    expect(fetchRows).toHaveBeenCalledTimes(2); // no retry loop after a failure
    const offline = vi.fn(async () => {
      throw new Error("offline");
    });
    vi.stubGlobal("fetch", offline);
    fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    expect(await screen.findByText(/Check your connection/)).toBeInTheDocument();
  });
});

function column(over: Partial<ColumnProfile>): ColumnProfile {
  return { ordinal: 1, name: "c", original_name: null, inferred_type: "text", null_count: 0, distinct_count: 3, stats: {}, ...over };
}

describe("profile panel", () => {
  it("waits for a pending profile", () => {
    render(<ProfilePanel profile={{ dataset_id: "d1", status: "pending", row_count: 10, columns: [], keys: [], links: [] }} />);
    expect(screen.getByText(/The profile is not ready yet/)).toBeInTheDocument();
  });

  it("shows types, formats, missing values and ranges", () => {
    const profile: DatasetProfile = {
      dataset_id: "d1",
      status: "profiled",
      row_count: 20_000_000,
      scanned_rows: 10_000_000,
      sampled: true,
      columns: [
        column({ ordinal: 1, name: "order_date", original_name: "Order Date", inferred_type: "date", null_count: 2_500_000,
          stats: { format: "%d/%m/%Y", ambiguous: true, min: "1/1/2024", max: "1/3/2024" } }),
        column({ ordinal: 2, name: "amount", inferred_type: "decimal", stats: { scale: 2, min: "-5.00", max: "12,34,567.50" } }),
        column({ ordinal: 3, name: "note", distinct_count: null, stats: { min_length: 1, max_length: 40 } }),
        column({ ordinal: 4, name: "fee", inferred_type: "amount",
          stats: { format: "decimal_comma", currency: "EUR", min: "3,5", max: "1.234,50",
            top_values: [{ value: "12,00", count: 1200 }, { value: "3,5", count: 4 }] } }),
        column({ ordinal: 5, name: "email", original_name: "E-mail ID",
          stats: { semantic: { type: "email", by: "values", share: 1 }, pii: { class: "pii", because: "values: email" } } }),
        column({ ordinal: 6, name: "pan",
          stats: { semantic: { type: "pan", by: "values", share: 1 }, pii: { class: "sensitive_pii", because: "values: pan" } } }),
      ],
      keys: [{ columns: ["order_date", "email"], uniqueness: 1 }],
      temporal: { columns: [], event_time: "order_date", first: "2024-01-01", last: "2024-03-01", span_days: 60, granularity: "month" },
      links: [
        { direction: "references", column: "email", other_dataset_id: "d9", other_dataset_name: "Customers",
          other_column: "mail", other_column_label: "Mail", containment: 0.987 },
      ],
    };
    render(<ProfilePanel profile={profile} />);
    expect(screen.getByText(/Based on the first 10,000,000 of 20,000,000 rows/)).toBeInTheDocument();
    const table = screen.getByRole("table", { name: "Column profile" });
    expect(within(table).getByText("Order Date")).toBeInTheDocument();
    expect(within(table).getByText("stored as order_date")).toBeInTheDocument();
    expect(within(table).getByText("DD/MM/YYYY")).toBeInTheDocument();
    expect(within(table).getByText(/also fits month-first/)).toBeInTheDocument();
    expect(within(table).getByText("(25%)")).toBeInTheDocument();
    expect(within(table).getByText("1/1/2024 – 1/3/2024")).toBeInTheDocument();
    expect(within(table).getByText("up to 2 decimal places")).toBeInTheDocument();
    expect(within(table).getByText("1–40 characters")).toBeInTheDocument();
    expect(within(table).getByText("Amount")).toBeInTheDocument();
    expect(within(table).getByText("1.234,56")).toBeInTheDocument();
    expect(within(table).getByText("in EUR")).toBeInTheDocument();
    expect(within(table).getByText("12,00 (1,200), 3,5 (4)")).toBeInTheDocument();
    expect(within(table).getAllByText("—")).toHaveLength(8); // no distinct estimate; five columns without top values, two without a range
    expect(within(table).getByText("E-mail")).toBeInTheDocument();
    expect(within(table).getByText("Personal data")).toBeInTheDocument();
    expect(within(table).getByText("Sensitive")).toBeInTheDocument();
    expect(screen.getByText("Order Date + E-mail ID")).toBeInTheDocument();
    expect(screen.getByText("1 Jan 2024 – 1 Mar 2024, monthly, by Order Date")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Customers · Mail (99 %)" })).toHaveAttribute("href", "/studio/datasets/d9");
  });

  it("describes keys and history in the file's own headers", () => {
    const cols = [column({ name: "joined", original_name: "Joined" }), column({ name: "member_id", original_name: "Member ID" })];
    expect(keyText({ columns: ["member_id"], uniqueness: 1 }, cols)).toBe("Member ID");
    expect(keyText({ columns: ["member_id", "gone"], uniqueness: 1 }, cols)).toBe("Member ID + gone");
    const history = { columns: [], event_time: "joined", first: "2024-01-05T10:30:00", last: "2024-01-05", granularity: "minute" };
    expect(historyText(history, cols)).toBe("5 Jan 2024, to the minute, by Joined");
    expect(historyText({ columns: [], event_time: null }, cols)).toBeUndefined();
    expect(day("not a date")).toBe("not a date");
    const link = { direction: "referenced_by" as const, column: "member_id", other_dataset_id: "d2", other_dataset_name: "Visits",
      other_column: "member_no", other_column_label: "Member No", containment: 1 };
    expect(linkText(link, cols)).toEqual({ mine: "Member ID", arrow: "←", theirs: "Visits · Member No (100 %)" });
  });

  it("lists the most frequent values", () => {
    const top = ["a", "b", "c", "d"].map((value, i) => ({ value, count: 10 - i }));
    expect(frequentValues({ stats: { top_values: top } })).toEqual({ text: "a (10), b (9), c (8), …", title: "a (10)\nb (9)\nc (8)\nd (7)" });
    expect(frequentValues({ stats: { top_values: [{ value: 1, count: 2 }, null] } })).toBeUndefined();
    expect(frequentValues({ stats: {} })).toBeUndefined();
  });

  it("describes ranges", () => {
    expect(columnRange({ stats: { min: "a", max: "a" } })).toBe("a");
    expect(columnRange({ stats: { min_length: 1, max_length: 1 } })).toBe("1 character");
    expect(columnRange({ stats: { min_length: 4, max_length: 4 } })).toBe("4 characters");
    expect(columnRange({ stats: {} })).toBeUndefined();
  });
});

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

describe("live refresh", () => {
  it("refreshes on the dataset's own events only", async () => {
    vi.stubGlobal("WebSocket", FakeSocket);
    vi.stubGlobal("fetch", vi.fn(async () => ({ ok: true, json: async () => ({ token: "jwt" }) })));
    FakeSocket.last = undefined;
    render(<LiveRefresh orgId="org-1" events={["dataset.profiled"]} datasetId="d1" realtimeUrl="ws://rt.test/v1/events" />);
    await waitFor(() => expect(FakeSocket.last).toBeDefined());
    const send = (e: Record<string, unknown>) => act(() => FakeSocket.last?.onmessage?.({ data: JSON.stringify(e) }));
    send({ type: "dataset.profiled", dataset_id: "other" });
    send({ type: "ingestion.batch.committed", dataset_id: "d1" });
    expect(refresh).not.toHaveBeenCalled();
    send({ type: "dataset.profiled", dataset_id: "d1" });
    expect(refresh).toHaveBeenCalledTimes(1);
  });

  it("refreshes once when the subscription starts, for events published before it", async () => {
    vi.stubGlobal("WebSocket", FakeSocket);
    vi.stubGlobal("fetch", vi.fn(async () => ({ ok: true, json: async () => ({ token: "jwt" }) })));
    FakeSocket.last = undefined;
    render(<LiveRefresh orgId="org-1" events={["dataset.profiled"]} realtimeUrl="ws://rt.test/v1/events" />);
    await waitFor(() => expect(FakeSocket.last).toBeDefined());
    const send = (e: Record<string, unknown>) => act(() => FakeSocket.last?.onmessage?.({ data: JSON.stringify(e) }));
    send({ type: "ping" });
    expect(refresh).not.toHaveBeenCalled();
    send({ type: "ready", org_id: "org-1" });
    expect(refresh).toHaveBeenCalledTimes(1);
  });

  it("refreshes by the clock where a page asks for it, and only while it is looked at", () => {
    vi.useFakeTimers();
    const seen = vi.spyOn(document, "visibilityState", "get").mockReturnValue("visible");
    try {
      const { unmount } = render(<LiveRefresh orgId="org-1" events={[]} everySeconds={5} />);
      vi.advanceTimersByTime(4_999);
      expect(refresh).not.toHaveBeenCalled();
      vi.advanceTimersByTime(5_001);
      expect(refresh).toHaveBeenCalledTimes(2);
      seen.mockReturnValue("hidden");
      vi.advanceTimersByTime(60_000);
      expect(refresh).toHaveBeenCalledTimes(2);
      seen.mockReturnValue("visible");
      unmount();
      vi.advanceTimersByTime(60_000);
      expect(refresh).toHaveBeenCalledTimes(2);
    } finally {
      seen.mockRestore();
      vi.useRealTimers();
    }
  });
});
