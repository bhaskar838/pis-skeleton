/**
 * A drive source's picked files (P4-T8b, ADR-0148). The API keeps the picks (`PUT /v1/sources/{id}/files`, by the
 * same rules as here) and says how they are picked (`GET .../picker`): Google Picker in the browser for Google Drive,
 * DCS's own folder listing for OneDrive and Dropbox, or the vendor simulator's page in development. Nothing here holds
 * a token: Google's lives in `google-picker.ts` for the Picker alone.
 */
import type { DriveEntry, DrivePick } from "@dcs/api-client";

export const MAX_PICKS = 50;
const PICK_ID = /^[A-Za-z0-9!._:@-]{1,200}$/;
export const DRIVE_CONNECTORS = new Set(["google_drive", "onedrive", "dropbox"]);

export type Pick = { id: string; name: string; drive_id?: string | null };

function keyOf(p: Pick): string {
  return `${p.drive_id ?? ""}/${p.id}`;
}

/** A pick the API would take: the vendor's IDs and a name of 1 to 255 characters. */
export function validPick(p: unknown): p is Pick {
  if (typeof p !== "object" || p === null) return false;
  const { id, name, drive_id } = p as Record<string, unknown>;
  if (typeof id !== "string" || !PICK_ID.test(id)) return false;
  if (typeof name !== "string" || name.length < 1 || name.length > 255) return false;
  return (
    drive_id === undefined || drive_id === null || (typeof drive_id === "string" && PICK_ID.test(drive_id))
  );
}

export type MergeResult = { ok: true; picks: Pick[] } | { ok: false; error: string };

/** The picks with `added` after them, each once; at most 50. */
export function mergePicks(current: Pick[], added: Pick[]): MergeResult {
  const seen = new Set(current.map(keyOf));
  const out = [...current];
  for (const p of added) {
    if (!validPick(p)) return { ok: false, error: "The picker answered a file DCS cannot read." };
    if (seen.has(keyOf(p))) continue;
    seen.add(keyOf(p));
    out.push({ id: p.id, name: p.name, drive_id: p.drive_id ?? null });
  }
  if (out.length > MAX_PICKS) return { ok: false, error: `Pick at most ${MAX_PICKS} files.` };
  return { ok: true, picks: out };
}

export function removePick(current: Pick[], gone: Pick): Pick[] {
  return current.filter((p) => keyOf(p) !== keyOf(gone));
}

/** The API's picks as the page keeps them. */
export function picksOf(files: DrivePick[] | null | undefined): Pick[] {
  return (files ?? []).map((f) => ({ id: f.id, name: f.name, drive_id: f.drive_id ?? null }));
}

/** A folder entry as a pick (files only). */
export function entryPick(e: DriveEntry): Pick | null {
  return e.folder ? null : { id: e.id, name: e.name, drive_id: e.drive_id ?? null };
}

/** The simulator's picker answers by postMessage; only its own origin and this request's channel count. */
export function simulatorPicks(
  event: { origin: string; data: unknown },
  url: string,
  channel: string,
): Pick[] | null {
  let origin: string;
  try {
    origin = new URL(url).origin;
  } catch {
    return null;
  }
  if (event.origin !== origin || typeof event.data !== "object" || event.data === null) return null;
  const { channel: got, picks } = event.data as Record<string, unknown>;
  if (got !== channel || !Array.isArray(picks) || !picks.every(validPick)) return null;
  return picks.map((p) => ({ id: p.id, name: p.name, drive_id: p.drive_id ?? null }));
}

/** A drive's name for its pages. */
export function driveLabel(connector: string): string {
  return (
    { google_drive: "Google Drive", onedrive: "OneDrive or SharePoint", dropbox: "Dropbox" }[connector] ??
    connector
  );
}

export function sizeText(bytes: number | null | undefined): string {
  if (bytes === null || bytes === undefined) return "";
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${Math.round(bytes / 1024)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}
