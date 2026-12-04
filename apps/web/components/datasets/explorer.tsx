"use client";

/**
 * D-02 explorer: a dataset's rows exactly as received (Bronze, ADR-0021). Rows and columns are windowed with fixed
 * sizes, so only the cells in view are in the DOM. Rows load in pages through /api/datasets/{id}/rows as you scroll;
 * "Go to row" jumps anywhere, since rows are numbered 1..N. Selecting a cell shows where in the file it came from.
 */
import type { DatasetRow, DatasetRowPage } from "@dcs/api-client";
import { Badge, Button, cn, formatNumber, Input, Notice } from "@dcs/ui";
import { type FormEvent, useEffect, useLayoutEffect, useRef, useState } from "react";

import { nearEnd, windowRange } from "@/lib/grid";
import { rowLocation, typeLabel } from "@/lib/ingest";

export interface ExplorerColumn {
  name: string;
  original: string | null;
}

interface Block {
  rows: DatasetRow[];
  next: number | null;
}

interface Selection {
  row: DatasetRow;
  column: number;
}

export const ROW_HEIGHT = 32;
const HEADER_HEIGHT = 52;
const COL_WIDTH = 176;
const NUMBER_WIDTH = 80;
const VIEWPORT = 480;
const PAGE = 500;
const MAX_BLOCK = 20_000;

export interface DatasetExplorerProps {
  datasetId: string;
  columns: ExplorerColumn[];
  types?: Record<string, string>; // column name → inferred type, once profiled
  total: number;
  initial: DatasetRowPage;
}

export function DatasetExplorer({ datasetId, columns, types = {}, total, initial }: DatasetExplorerProps) {
  const [block, setBlock] = useState<Block>({ rows: initial.rows, next: initial.next_cursor });
  const [scroll, setScroll] = useState({ top: 0, left: 0 });
  const [size, setSize] = useState({ width: 0, height: 0 });
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string>();
  const [selected, setSelected] = useState<Selection>();
  const [jump, setJump] = useState("");
  const scroller = useRef<HTMLDivElement>(null);
  const inflight = useRef(false);

  useLayoutEffect(() => {
    const el = scroller.current;
    if (!el) return;
    const measure = () => setSize({ width: el.clientWidth, height: el.clientHeight });
    measure();
    if (typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(measure);
    observer.observe(el);
    return () => observer.disconnect();
  }, []);

  const count = block.rows.length;
  const rowsInView = windowRange({
    scrollTop: scroll.top,
    height: (size.height || VIEWPORT) - HEADER_HEIGHT,
    rowHeight: ROW_HEIGHT,
    count,
  });
  const colsInView = windowRange({
    scrollTop: scroll.left,
    height: (size.width || 1200) - NUMBER_WIDTH,
    rowHeight: COL_WIDTH,
    count: columns.length,
    overscan: 2,
  });
  const visibleColumns = columns.slice(colsInView.start, colsInView.end);
  const capped = count >= MAX_BLOCK;
  const first = block.rows[0]?.row_number;
  const last = block.rows[count - 1]?.row_number;

  async function load(cursor: number, mode: "append" | "replace") {
    if (inflight.current) return;
    inflight.current = true;
    setLoading(true);
    setError(undefined);
    try {
      const resp = await fetch(`/api/datasets/${datasetId}/rows?cursor=${cursor}&limit=${PAGE}`, { cache: "no-store" });
      const body = (await resp.json().catch(() => null)) as (DatasetRowPage & { error?: string }) | null;
      if (!resp.ok || !body) {
        setError(typeof body?.error === "string" ? body.error : "The rows could not be loaded.");
        return;
      }
      if (mode === "append") {
        setBlock((prev) => ({ rows: [...prev.rows, ...body.rows], next: body.next_cursor }));
      } else {
        setBlock({ rows: body.rows, next: body.next_cursor });
        setSelected(undefined);
        if (scroller.current) scroller.current.scrollTop = 0;
        setScroll((s) => ({ ...s, top: 0 }));
      }
    } catch {
      setError("The rows could not be loaded. Check your connection and try again.");
    } finally {
      inflight.current = false;
      setLoading(false);
    }
  }

  useEffect(() => {
    if (error || block.next === null || capped || !nearEnd(rowsInView, count)) return;
    void load(block.next, "append");
    // eslint-disable-next-line react-hooks/exhaustive-deps -- load is stable enough: it only reads its arguments and refs
  }, [rowsInView.end, block.next, count, capped, error]);

  function goTo(e: FormEvent) {
    e.preventDefault();
    const n = Number(jump);
    if (!Number.isInteger(n) || n < 1 || n > total) {
      setError(`Enter a row number from 1 to ${formatNumber(total)}.`);
      return;
    }
    void load(n - 1, "replace");
  }

  const innerWidth = NUMBER_WIDTH + columns.length * COL_WIDTH;
  const value = selected ? selected.row.values[selected.column] : undefined;
  const selectedColumn = selected ? columns[selected.column] : undefined;

  return (
    <div className="flex flex-col gap-3">
      <div className="flex flex-wrap items-center justify-between gap-3 text-sm">
        <p className="text-muted-foreground" aria-live="polite">
          {count > 0 && first !== undefined && last !== undefined
            ? `Rows ${formatNumber(first)}–${formatNumber(last)} of ${formatNumber(total)} loaded`
            : "No rows"}
          {loading ? " · loading…" : ""}
        </p>
        <form onSubmit={goTo} className="flex items-center gap-2">
          <label htmlFor="go-to-row" className="text-muted-foreground">
            Go to row
          </label>
          <Input
            id="go-to-row"
            inputMode="numeric"
            className="h-8 w-28"
            value={jump}
            onChange={(e) => setJump(e.target.value.replace(/[^\d]/g, ""))}
          />
          <Button type="submit" size="sm" variant="outline" disabled={loading}>
            Go
          </Button>
        </form>
      </div>

      <div
        ref={scroller}
        className="relative overflow-auto rounded-lg border border-border bg-background"
        style={{ height: VIEWPORT }}
        onScroll={(e) => setScroll({ top: e.currentTarget.scrollTop, left: e.currentTarget.scrollLeft })}
        role="table"
        aria-label="Dataset rows"
        aria-rowcount={total + 1}
        aria-colcount={columns.length + 1}
      >
        <div className="relative" style={{ width: innerWidth, height: HEADER_HEIGHT + count * ROW_HEIGHT }}>
          <div role="row" aria-rowindex={1} className="sticky top-0 z-20 flex border-b border-border bg-muted text-xs" style={{ height: HEADER_HEIGHT, width: innerWidth }}>
            <div role="columnheader" className="sticky left-0 z-30 flex items-center border-r border-border bg-muted px-3 font-medium text-muted-foreground" style={{ width: NUMBER_WIDTH, minWidth: NUMBER_WIDTH }}>
              Row
            </div>
            <div style={{ width: colsInView.before, minWidth: colsInView.before }} aria-hidden />
            {visibleColumns.map((c, i) => {
              const type = types[c.name];
              return (
                <div
                  key={c.name}
                  role="columnheader"
                  aria-colindex={colsInView.start + i + 2}
                  className="flex flex-col justify-center gap-0.5 border-r border-border px-3"
                  style={{ width: COL_WIDTH, minWidth: COL_WIDTH }}
                  title={c.original && c.original !== c.name ? `${c.name} (in the file: ${c.original})` : c.name}
                >
                  <span className="truncate font-medium text-foreground">{c.original ?? c.name}</span>
                  <span className="flex items-center gap-1 truncate text-muted-foreground">
                    {type ? <Badge className="px-1.5 py-0 text-[10px]">{typeLabel(type)}</Badge> : null}
                    {c.original && c.original !== c.name ? <span className="truncate">{c.name}</span> : null}
                  </span>
                </div>
              );
            })}
          </div>
          {block.rows.slice(rowsInView.start, rowsInView.end).map((row, i) => {
            const index = rowsInView.start + i;
            return (
              <div
                key={row.row_number}
                role="row"
                aria-rowindex={row.row_number + 1}
                className="absolute left-0 flex border-b border-border"
                style={{ top: HEADER_HEIGHT + index * ROW_HEIGHT, height: ROW_HEIGHT, width: innerWidth }}
              >
                <div role="rowheader" className="sticky left-0 z-10 flex items-center justify-end border-r border-border bg-muted/80 px-3 text-xs tabular-nums text-muted-foreground" style={{ width: NUMBER_WIDTH, minWidth: NUMBER_WIDTH }}>
                  {formatNumber(row.row_number)}
                </div>
                <div style={{ width: colsInView.before, minWidth: colsInView.before }} aria-hidden />
                {visibleColumns.map((c, j) => {
                  const column = colsInView.start + j;
                  const cell = row.values[column];
                  const active = selected?.row.row_number === row.row_number && selected.column === column;
                  return (
                    <div key={c.name} role="cell" aria-colindex={column + 2} style={{ width: COL_WIDTH, minWidth: COL_WIDTH }} className="border-r border-border">
                      <button
                        type="button"
                        onClick={() => setSelected({ row, column })}
                        aria-pressed={active}
                        className={cn(
                          "h-full w-full truncate px-3 text-left hover:bg-muted/60 focus:outline-none focus-visible:ring-2 focus-visible:ring-ring",
                          active && "bg-accent",
                          cell === null && "text-muted-foreground",
                        )}
                      >
                        {cell === null || cell === undefined ? "—" : cell}
                      </button>
                    </div>
                  );
                })}
              </div>
            );
          })}
        </div>
      </div>

      {error ? (
        <Notice tone="danger">
          <span>{error}</span>{" "}
          {block.next !== null ? (
            <Button type="button" size="sm" variant="outline" className="ml-2" onClick={() => setError(undefined)}>
              Try again
            </Button>
          ) : null}
        </Notice>
      ) : null}
      {capped && block.next !== null ? (
        <Notice>{`${formatNumber(count)} rows are loaded, the most at once. Use Go to row to see rows further down.`}</Notice>
      ) : null}

      {selected && selectedColumn ? (
        <section aria-label="Selected cell" className="rounded-lg border border-border p-4 text-sm">
          <dl className="grid grid-cols-[max-content_1fr] gap-x-4 gap-y-1">
            <dt className="text-muted-foreground">Row</dt>
            <dd>{formatNumber(selected.row.row_number)}</dd>
            <dt className="text-muted-foreground">Column</dt>
            <dd>
              {selectedColumn.original ?? selectedColumn.name}
              {selectedColumn.original && selectedColumn.original !== selectedColumn.name ? (
                <span className="text-muted-foreground"> (stored as {selectedColumn.name})</span>
              ) : null}
            </dd>
            <dt className="text-muted-foreground">In the file</dt>
            <dd>{rowLocation(selected.row.locator) ?? "Not recorded"}</dd>
            <dt className="text-muted-foreground">Value</dt>
            <dd className="whitespace-pre-wrap break-words font-mono">
              {value === null || value === undefined ? (
                <span className="font-sans text-muted-foreground">No value</span>
              ) : value === "" ? (
                <span className="font-sans text-muted-foreground">Empty text</span>
              ) : (
                value
              )}
            </dd>
          </dl>
        </section>
      ) : null}
    </div>
  );
}
