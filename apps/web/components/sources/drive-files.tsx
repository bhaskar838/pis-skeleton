"use client";

/**
 * S-08's Files tab for a drive source (P4-T8b, ADR-0148): the files DCS reads, removed or added. Google Drive adds
 * through Google Picker (`pickWithGoogle`, its own short-lived token in the browser); OneDrive and Dropbox through
 * DCS's own folder listing, which the acquire worker answers, so no token reaches this page; in development the vendor
 * simulator's picker page. Only IDs and names are saved.
 */
import type { DriveEntry, DrivePicker } from "@dcs/api-client";
import { Badge, Button, Card, CardContent, CardHeader, CardTitle, EmptyState, Notice } from "@dcs/ui";
import { useEffect, useRef, useState, useTransition } from "react";

import type { BrowseResult, PickerResult, SourceResult } from "@/app/(app)/sources/actions";
import {
  entryPick,
  MAX_PICKS,
  mergePicks,
  type Pick,
  removePick,
  simulatorPicks,
  sizeText,
} from "@/lib/drives";
import { type GooglePickerConfig, pickWithGoogle } from "@/lib/google-picker";

export interface DriveFilesProps {
  sourceId: string;
  label: string;
  initial: Pick[];
  canWrite: boolean;
  picker: (sourceId: string) => Promise<PickerResult>;
  browse: (sourceId: string, folder?: string, drive?: string) => Promise<BrowseResult>;
  save: (sourceId: string, picks: Pick[]) => Promise<SourceResult>;
  /** Google Picker; tests replace it. */
  google?: (cfg: GooglePickerConfig) => Promise<Pick[]>;
}

type Folder = { id?: string; drive?: string; name: string };

const POPUP = "width=520,height=640";

export function DriveFiles({
  sourceId,
  label,
  initial,
  canWrite,
  picker,
  browse,
  save,
  google = pickWithGoogle,
}: DriveFilesProps) {
  const [picks, setPicks] = useState<Pick[]>(initial);
  const [error, setError] = useState<string>();
  const [saved, setSaved] = useState(false);
  const [browsing, setBrowsing] = useState(false);
  const [pending, startTransition] = useTransition();
  const stopListening = useRef<() => void>(undefined);

  useEffect(() => () => stopListening.current?.(), []);

  function keep(next: Pick[]) {
    setError(undefined);
    setSaved(false);
    startTransition(async () => {
      const result = await save(sourceId, next);
      if (!result.ok) setError(result.error);
      else {
        setPicks(next);
        setSaved(true);
      }
    });
  }

  function add(found: Pick[]) {
    if (found.length === 0) return;
    const merged = mergePicks(picks, found);
    if (!merged.ok) setError(merged.error);
    else keep(merged.picks);
  }

  function viaSimulator(p: DrivePicker) {
    if (!p.url) return setError("The picker could not be opened.");
    const channel = crypto.randomUUID().replaceAll("-", "");
    const url = new URL(p.url);
    url.searchParams.set("origin", window.location.origin);
    url.searchParams.set("channel", channel);
    const listener = (event: MessageEvent) => {
      const found = simulatorPicks(event, p.url ?? "", channel);
      if (found === null) return; // another window's message, or not the picker's
      stopListening.current?.();
      add(found);
    };
    window.addEventListener("message", listener);
    stopListening.current = () => window.removeEventListener("message", listener);
    window.open(url.toString(), "dcs-picker", POPUP);
  }

  function choose() {
    setError(undefined);
    setSaved(false);
    startTransition(async () => {
      const result = await picker(sourceId);
      if (!result.ok) return setError(result.error);
      const p = result.picker;
      if (p.mode === "browse") setBrowsing(true);
      else if (p.mode === "simulator") viaSimulator(p);
      else if (p.client_id && p.api_key && p.app_id && p.scope) {
        try {
          add(await google({ client_id: p.client_id, api_key: p.api_key, app_id: p.app_id, scope: p.scope }));
        } catch (e) {
          setError(e instanceof Error ? e.message : "Google's picker could not be opened.");
        }
      } else setError("The picker could not be opened.");
    });
  }

  return (
    <div className="flex max-w-2xl flex-col gap-4">
      <p className="text-sm text-muted-foreground">
        The files DCS reads from {label}. Each is fetched again when it changes and read as an upload; DCS
        reads nothing else of your drive.
      </p>
      {picks.length === 0 ? (
        <EmptyState
          title="No files picked yet"
          description="Choose the spreadsheets and exports DCS should read."
        />
      ) : (
        <ul aria-label="Picked files" className="flex flex-col divide-y rounded-md border">
          {picks.map((p) => (
            <li
              key={`${p.drive_id ?? ""}/${p.id}`}
              className="flex items-center justify-between gap-3 p-3 text-sm"
            >
              <span className="truncate">{p.name}</span>
              {canWrite ? (
                <Button
                  size="sm"
                  variant="ghost"
                  disabled={pending || picks.length === 1}
                  aria-label={`Stop reading ${p.name}`}
                  onClick={() => keep(removePick(picks, p))}
                >
                  Remove
                </Button>
              ) : null}
            </li>
          ))}
        </ul>
      )}
      {canWrite ? (
        <div className="flex items-center gap-3">
          <Button onClick={choose} disabled={pending || picks.length >= MAX_PICKS}>
            {pending ? "Working…" : "Choose files"}
          </Button>
          <span className="text-xs text-muted-foreground">
            {picks.length} of at most {MAX_PICKS}
          </span>
        </div>
      ) : null}
      {error ? <Notice tone="danger">{error}</Notice> : null}
      {saved ? <Notice tone="success">Saved. The next sync reads the files you picked.</Notice> : null}
      {browsing ? (
        <DriveBrowser
          sourceId={sourceId}
          label={label}
          browse={browse}
          onCancel={() => setBrowsing(false)}
          onPick={(found) => {
            setBrowsing(false);
            add(found);
          }}
        />
      ) : null}
    </div>
  );
}

interface BrowserProps {
  sourceId: string;
  label: string;
  browse: DriveFilesProps["browse"];
  onPick: (picks: Pick[]) => void;
  onCancel: () => void;
}

/** DCS's own picker: one folder at a time, as the acquire worker lists it. */
function DriveBrowser({ sourceId, label, browse, onPick, onCancel }: BrowserProps) {
  const [path, setPath] = useState<Folder[]>([{ name: label }]);
  const [entries, setEntries] = useState<DriveEntry[] | null>(null);
  const [more, setMore] = useState(false);
  const [chosen, setChosen] = useState<Map<string, Pick>>(new Map());
  const [error, setError] = useState<string>();
  const [loading, startLoading] = useTransition();
  const here = path[path.length - 1] as Folder;

  useEffect(() => {
    setError(undefined);
    startLoading(async () => {
      const result = await browse(sourceId, here.id, here.drive);
      if (!result.ok) return setError(result.error);
      if (result.listing.reason)
        return setError(`${label} did not list this folder (${result.listing.reason}).`);
      setEntries(result.listing.entries);
      setMore(result.listing.more);
    });
  }, [browse, sourceId, here.id, here.drive, label]);

  return (
    <Card>
      <CardHeader>
        <CardTitle>Choose files</CardTitle>
        <nav aria-label="Folder" className="flex flex-wrap gap-1 text-sm">
          {path.map((f, i) => (
            <button
              key={`${f.drive ?? ""}/${f.id ?? "top"}/${i}`}
              type="button"
              className="text-primary underline-offset-4 hover:underline disabled:text-foreground disabled:no-underline"
              disabled={i === path.length - 1}
              onClick={() => setPath(path.slice(0, i + 1))}
            >
              {i > 0 ? "/ " : ""}
              {f.name}
            </button>
          ))}
        </nav>
      </CardHeader>
      <CardContent className="flex flex-col gap-3">
        {loading ? <p className="text-sm text-muted-foreground">Listing…</p> : null}
        {error ? <Notice tone="danger">{error}</Notice> : null}
        {!loading && entries !== null && entries.length === 0 ? (
          <p className="text-sm text-muted-foreground">This folder is empty.</p>
        ) : null}
        {!loading && entries && entries.length > 0 ? (
          <ul aria-label="Folder contents" className="flex max-h-80 flex-col overflow-y-auto">
            {entries.map((e) => {
              const pick = entryPick(e);
              const key = `${e.drive_id ?? ""}/${e.id}`;
              return (
                <li key={key} className="flex items-center gap-2 py-1 text-sm">
                  {pick ? (
                    <label className="flex flex-1 items-center gap-2">
                      <input
                        type="checkbox"
                        checked={chosen.has(key)}
                        onChange={(ev) => {
                          const next = new Map(chosen);
                          if (ev.target.checked) next.set(key, pick);
                          else next.delete(key);
                          setChosen(next);
                        }}
                      />
                      <span className="truncate">{e.name}</span>
                      <span className="ml-auto text-xs text-muted-foreground">{sizeText(e.size)}</span>
                    </label>
                  ) : (
                    <button
                      type="button"
                      className="flex flex-1 items-center gap-2 text-left text-primary underline-offset-4 hover:underline"
                      onClick={() =>
                        setPath([...path, { id: e.id, drive: e.drive_id ?? undefined, name: e.name }])
                      }
                    >
                      <Badge>Folder</Badge>
                      {e.name}
                    </button>
                  )}
                </li>
              );
            })}
          </ul>
        ) : null}
        {more ? (
          <p className="text-xs text-muted-foreground">
            This folder holds more than DCS lists; open a subfolder.
          </p>
        ) : null}
        <div className="flex gap-2">
          <Button disabled={chosen.size === 0} onClick={() => onPick([...chosen.values()])}>
            Add {chosen.size || ""} {chosen.size === 1 ? "file" : "files"}
          </Button>
          <Button variant="ghost" onClick={onCancel}>
            Cancel
          </Button>
        </div>
      </CardContent>
    </Card>
  );
}
