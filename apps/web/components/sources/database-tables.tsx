"use client";

/**
 * The tables of a database source (S-04's last step and S-08's Tables tab; P5-T8a, ADR-0156), one a paired computer
 * reads too (P5-T5b, ADR-0178): what DCS found when it last looked, which of them it reads, and how. A table with a key is read by the column its owner confirms, so a sync
 * brings only new and changed rows; one without a key is read whole each time, unless the owner names the columns that
 * identify a row. Names and types come from the database: text only. The API checks every choice again.
 */
import type { Source, SourceColumn, SourceTable, SourceTables, TableChoice } from "@dcs/api-client";
import { Badge, Button, Input, Label, Notice, relativeTime, Select } from "@dcs/ui";
import { useCallback, useEffect, useRef, useState, useTransition } from "react";

import type { LookResult, SourceResult, TableResult } from "@/app/(app)/sources/actions";
import { bridgeReason } from "@/lib/bridge";
import {
  choicesOf,
  cursorChoices,
  databaseReason,
  findTables,
  firstPick,
  hasKey,
  missingTables,
  type Picks,
  picksOf,
  rowsText,
  samePicks,
  SHOWN_MAX,
  TABLES_MAX,
  withKey,
} from "@/lib/databases";
import { chosenTables } from "@/lib/sources";

export interface DatabaseTablesProps {
  sourceId: string;
  connector?: string;
  /** What a paired computer reads it by, when DCS does not itself: what is in the way is that computer's. */
  office?: string;
  /** What DCS last found; null: it has not looked yet. */
  initial: SourceTables | null;
  chosen: TableChoice[];
  canWrite: boolean;
  /** Look at once when nothing has been found yet (S-04, right after the sign-in test). */
  lookFirst?: boolean;
  look: (sourceId: string) => Promise<LookResult>;
  found: (sourceId: string) => Promise<LookResult>;
  columns: (sourceId: string, stream: string) => Promise<TableResult>;
  save: (sourceId: string, patch: { tables: TableChoice[] }) => Promise<SourceResult>;
  onSaved?: (source: Source) => void;
  /** How often to ask whether a long look has finished, and how many times (tests shorten both). */
  pollMs?: number;
  polls?: number;
}

/** Why there may be no table to choose, by who looked: DCS, or a computer by one of its adapters. */
function noTables(office: string | undefined): string {
  if (!office) return "DCS found no table its user may read. Run the snippet's GRANT lines for the schema that holds your tables, then look again.";
  return office === "odbc"
    ? "The computer found no table in it that DCS may read. Check on the DCS Bridge page there that this is the right file or data source, then look again."
    : "The computer found no table the database's user may read. Give the user saved there the right to read the schema that holds your tables, then look again.";
}

const NONE: SourceTables = { tables: [], left_out: 0, found_at: null, looked_at: null, reason: null };

export function DatabaseTables({
  sourceId,
  connector,
  office,
  initial,
  chosen,
  canWrite,
  lookFirst = false,
  look,
  found,
  columns,
  save,
  onSaved,
  pollMs = 5000,
  polls = 150,
}: DatabaseTablesProps) {
  const [held, setHeld] = useState<SourceTables>(initial ?? NONE);
  const [saved, setSaved] = useState<Picks>(() => picksOf(chosen));
  const [picks, setPicks] = useState<Picks>(saved);
  const [query, setQuery] = useState("");
  const [onlyChosen, setOnlyChosen] = useState(false);
  const [error, setError] = useState<string>();
  const [done, setDone] = useState(false);
  const [waiting, setWaiting] = useState(false); // a look goes on after its request ended
  const [looking, startLook] = useTransition();
  const [saving, startSave] = useTransition();
  const started = useRef(false);

  const lookNow = useCallback(() => {
    setError(undefined);
    setDone(false);
    startLook(async () => {
      const result = await look(sourceId);
      if (!result.ok) {
        setError(result.error);
        return;
      }
      setHeld(result.tables);
      setWaiting(result.looking);
    });
  }, [look, sourceId]);

  useEffect(() => {
    if (!lookFirst || started.current) return;
    started.current = true; // once, though React may run an effect twice
    lookNow();
  }, [lookFirst, lookNow]);

  const lookedAt = held.looked_at;
  useEffect(() => {
    if (!waiting) return;
    let left = polls;
    const timer = setInterval(() => {
      left -= 1;
      void found(sourceId).then((result) => {
        if (result.ok && result.tables.looked_at !== lookedAt) {
          clearInterval(timer);
          setHeld(result.tables);
          setWaiting(false);
        } else if (left <= 0) {
          clearInterval(timer);
          setWaiting(false);
          setError("DCS is still reading the database's tables. Look again in a few minutes.");
        }
      });
    }, pollMs);
    return () => clearInterval(timer);
  }, [waiting, lookedAt, found, sourceId, pollMs, polls]);

  function change(stream: string, pick: Picks[string] | null) {
    setDone(false);
    setPicks((old) =>
      pick ? { ...old, [stream]: pick } : Object.fromEntries(Object.entries(old).filter(([name]) => name !== stream)),
    );
  }

  function submit() {
    setError(undefined);
    setDone(false);
    startSave(async () => {
      const result = await save(sourceId, { tables: choicesOf(picks) });
      if (!result.ok) {
        setError(result.error);
        return;
      }
      const now = picksOf(chosenTables(result.source) ?? choicesOf(picks));
      setSaved(now);
      setPicks(now);
      setDone(true);
      onSaved?.(result.source);
    });
  }

  const busy = looking || waiting;
  const count = Object.keys(picks).length;
  const missing = held.found_at ? missingTables(picks, held.tables) : [];
  const matching = findTables(held.tables, query).filter((t) => !onlyChosen || Boolean(picks[t.stream]));
  const shown = matching.slice(0, SHOWN_MAX);
  const reason = office ? bridgeReason(held.reason, office) : databaseReason(held.reason, connector);

  return (
    <section className="flex flex-col gap-3" aria-label="Tables to read">
      {!canWrite ? <Notice>You can see which tables this source reads. Owners, admins and data managers can change them.</Notice> : null}
      <div className="flex flex-wrap items-center gap-3 text-sm">
        <span className="text-muted-foreground" role="status">
          {busy
            ? waiting
              ? office
                ? "The computer has not answered yet. This page follows it."
                : "This is a large database: DCS is still reading its tables' names. This page follows it."
              : office
                ? "Asking the computer…"
                : "Looking into the database…"
            : held.found_at
              ? `${held.tables.length.toLocaleString("en-IN")} ${held.tables.length === 1 ? "table" : "tables"}, found ${relativeTime(held.found_at)}`
              : "DCS has not looked into this database yet."}
        </span>
        <Button size="sm" variant="outline" disabled={busy || saving} onClick={lookNow}>
          {held.found_at ? "Look again" : "Find its tables"}
        </Button>
      </div>
      {reason && !busy ? (
        <Notice tone="danger">
          <p className="font-medium">{reason.title}</p>
          <p className="mt-1">{reason.help}</p>
          {held.found_at ? <p className="mt-1">The tables below are those DCS found before.</p> : null}
        </Notice>
      ) : null}
      {held.left_out > 0 ? (
        <Notice tone="warning">
          {held.left_out.toLocaleString("en-IN")} more {held.left_out === 1 ? "table is" : "tables are"} not listed: DCS lists
          five thousand at most. Give its user fewer schemas to read the ones you need.
        </Notice>
      ) : null}
      {missing.length > 0 ? (
        <Notice tone="warning">
          <p className="font-medium">Chosen, but not in the database when DCS last looked</p>
          <ul className="mt-2 flex flex-col gap-1">
            {missing.map((stream) => (
              <li key={stream} className="flex flex-wrap items-center gap-2">
                <code>{stream}</code>
                {canWrite ? (
                  <Button size="sm" variant="ghost" disabled={saving} onClick={() => change(stream, null)}>
                    Stop reading {stream}
                  </Button>
                ) : null}
              </li>
            ))}
          </ul>
        </Notice>
      ) : null}
      {held.tables.length > 0 ? (
        <>
          <div className="flex flex-wrap items-center gap-3 text-sm">
            <Input
              type="search"
              aria-label="Find a table"
              placeholder="Find a table"
              className="max-w-xs"
              value={query}
              onChange={(e) => setQuery(e.target.value)}
            />
            <label className="flex items-center gap-2">
              <input type="checkbox" checked={onlyChosen} onChange={(e) => setOnlyChosen(e.target.checked)} />
              Only the chosen ones
            </label>
            <span className="text-muted-foreground">{count.toLocaleString("en-IN")} chosen</span>
          </div>
          {shown.length === 0 ? (
            <p className="text-sm text-muted-foreground">No table matches.</p>
          ) : (
            <ul className="flex flex-col divide-y divide-border rounded-md border border-border" aria-label="Tables">
              {shown.map((t) => (
                <TableRow
                  key={t.stream}
                  sourceId={sourceId}
                  table={t}
                  pick={picks[t.stream]}
                  disabled={!canWrite || saving || (!picks[t.stream] && count >= TABLES_MAX)}
                  columns={columns}
                  onChange={(pick) => change(t.stream, pick)}
                />
              ))}
            </ul>
          )}
          {matching.length > shown.length ? (
            <p className="text-sm text-muted-foreground">
              Showing {shown.length} of {matching.length.toLocaleString("en-IN")}. Type part of a name to find the others.
            </p>
          ) : null}
          {count >= TABLES_MAX ? <Notice>One source reads at most {TABLES_MAX} tables.</Notice> : null}
        </>
      ) : held.found_at && !busy ? (
        <Notice tone="warning">{noTables(office)}</Notice>
      ) : null}
      {error ? <Notice tone="danger">{error}</Notice> : null}
      {done ? <Notice tone="success">Saved. The next sync reads these tables.</Notice> : null}
      {canWrite && (held.tables.length > 0 || missing.length > 0) ? (
        <div>
          <Button disabled={saving || samePicks(picks, saved)} onClick={submit}>
            {saving ? "Saving…" : "Save tables"}
          </Button>
        </div>
      ) : null}
    </section>
  );
}

function TableRow({
  sourceId,
  table,
  pick,
  disabled,
  columns,
  onChange,
}: {
  sourceId: string;
  table: SourceTable;
  pick?: Picks[string];
  disabled: boolean;
  columns: DatabaseTablesProps["columns"];
  onChange: (pick: Picks[string] | null) => void;
}) {
  const [open, setOpen] = useState(false);
  const [known, setKnown] = useState<SourceColumn[]>();
  const [error, setError] = useState<string>();
  const [loading, startLoad] = useTransition();
  const id = `table-${table.stream}`;
  const facts = [
    table.kind === "view" ? "View" : null,
    rowsText(table.estimated_rows),
    `${table.column_count} ${table.column_count === 1 ? "column" : "columns"}`,
    table.key.length > 0 ? `key: ${table.key.join(", ")}` : null,
  ].filter(Boolean);

  function toggle() {
    setOpen(!open);
    if (open || known) return;
    setError(undefined);
    startLoad(async () => {
      const result = await columns(sourceId, table.stream);
      if (result.ok) setKnown(result.table.columns);
      else setError(result.error);
    });
  }

  const cursors = cursorChoices(table, known, pick?.cursor ?? null);
  return (
    <li className="flex flex-col gap-2 p-3 text-sm" data-table={table.stream}>
      <div className="flex items-start gap-3">
        <input
          id={id}
          type="checkbox"
          className="mt-1"
          checked={Boolean(pick)}
          disabled={disabled}
          onChange={(e) => onChange(e.target.checked ? firstPick(table) : null)}
        />
        <div className="min-w-0 flex-1">
          <Label htmlFor={id} className="break-all">
            {table.title}
          </Label>
          <p className="text-xs text-muted-foreground">{facts.join(" · ")}</p>
        </div>
        {table.key.length === 0 ? <Badge tone="warning">No key</Badge> : null}
        <Button size="sm" variant="ghost" aria-expanded={open} aria-label={`Columns of ${table.title}`} onClick={toggle}>
          {open ? "Hide columns" : "Columns"}
        </Button>
      </div>
      {pick ? (
        <div className="ml-6 flex flex-wrap items-center gap-2">
          {hasKey(table, pick) ? (
            <>
              <Label htmlFor={`${id}-cursor`}>Each sync reads</Label>
              <Select
                id={`${id}-cursor`}
                className="w-auto"
                value={pick.cursor ?? ""}
                disabled={disabled}
                onChange={(e) => onChange({ ...pick, cursor: e.target.value || null })}
              >
                <option value="">the whole table</option>
                {cursors.map((c) => (
                  <option key={c} value={c}>
                    new and changed rows, by {c}
                  </option>
                ))}
              </Select>
              {pick.cursor ? (
                <p className="w-full text-xs text-muted-foreground">
                  Choose a column that moves whenever a row changes, such as the time of its last change. DCS still reads the
                  whole table now and then, for rows that changed without moving it.
                </p>
              ) : null}
            </>
          ) : (
            <p className="text-xs text-muted-foreground">
              Read whole each sync: this table has no key, so DCS cannot tell its rows apart. If some columns together
              identify a row, open its columns and mark them.
            </p>
          )}
        </div>
      ) : null}
      {open ? (
        <div className="ml-6">
          {loading ? <p className="text-xs text-muted-foreground">Reading its columns…</p> : null}
          {error ? <Notice tone="danger">{error}</Notice> : null}
          {known ? (
            <ul className="flex flex-col gap-1 text-xs" aria-label={`Columns of ${table.title}`}>
              {known.map((c) => (
                <li key={c.name} className="flex flex-wrap items-center gap-2">
                  {pick && table.key.length === 0 ? (
                    <label className="flex items-center gap-1">
                      <input
                        type="checkbox"
                        checked={pick.key.includes(c.name)}
                        disabled={disabled}
                        aria-label={`${c.name} identifies a row`}
                        onChange={(e) =>
                          onChange(withKey(pick, e.target.checked ? [...pick.key, c.name] : pick.key.filter((k) => k !== c.name), known))
                        }
                      />
                      Key
                    </label>
                  ) : null}
                  <span className="break-all font-medium">{c.name}</span>
                  <span className="text-muted-foreground">{c.type}</span>
                  {table.key.includes(c.name) ? <Badge tone="neutral">Key</Badge> : null}
                </li>
              ))}
            </ul>
          ) : null}
        </div>
      ) : null}
    </li>
  );
}
