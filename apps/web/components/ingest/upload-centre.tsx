"use client";

/**
 * S-05 upload centre: drop or choose files, send them with tus (resumable, ADR-0014) and watch them being processed
 * live (`ingest.status` over realtime-gw, polling as a fallback). The server list is the source of truth; live
 * events and local transfer progress only fill the gaps until the next refresh.
 */
import type { Upload } from "@dcs/api-client";
import { Badge, Button, cn, EmptyState, Notice, relativeTime, Table, TBody, TD, TH, THead, TR } from "@dcs/ui";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { useEffect, useMemo, useRef, useState } from "react";
import { Upload as TusUpload } from "tus-js-client";

import { type LiveEvent, useLiveEvents } from "@/components/shell/live";
import { channelLabel, formatBytes, isTerminal, reasonText, REASONS, statusLabel, stepLabel, uploadReason } from "@/lib/ingest";

import type { ReingestResult, StartResult } from "@/app/(app)/sources/upload/actions";

interface Transfer {
  sent: number;
  size: number;
  state: "sending" | "sent" | "stopped";
}

interface Live {
  status: string;
  step?: string;
  reason?: string;
}

export interface UploadCentreProps {
  orgId: string;
  uploads: Upload[];
  canWrite: boolean;
  canViewDatasets: boolean;
  realtimeUrl?: string;
  olderHref?: string;
  start: (input: { filename: string; size: number; contentType?: string }) => Promise<StartResult>;
  reingest: (uploadId: string) => Promise<ReingestResult>;
}

const RETRY_DELAYS = [0, 1000, 3000, 5000, 10_000, 20_000];
const POLL_MS = 5000;

/** What to show for one upload: a terminal server state wins, then live events, then local transfer progress. */
export function effectiveStatus(upload: Upload, live?: Live, transfer?: Transfer): Live {
  if (isTerminal(upload.status)) return { status: upload.status, reason: uploadReason(upload) };
  if (live) return live;
  if (transfer?.state === "sending" || transfer?.state === "stopped") return { status: "uploading" };
  if (transfer?.state === "sent" && (upload.status === "ticketed" || upload.status === "uploading")) return { status: "uploaded" };
  return { status: upload.status, reason: uploadReason(upload) };
}

export function UploadCentre({ orgId, uploads, canWrite, canViewDatasets, realtimeUrl, olderHref, start, reingest }: UploadCentreProps) {
  const router = useRouter();
  const [added, setAdded] = useState<Upload[]>([]);
  const [transfers, setTransfers] = useState<Record<string, Transfer>>({});
  const [live, setLive] = useState<Record<string, Live>>({});
  const [problems, setProblems] = useState<string[]>([]);
  const [dragging, setDragging] = useState(false);
  const input = useRef<HTMLInputElement>(null);
  const active = useRef(new Map<string, TusUpload>());

  const rows = useMemo(() => {
    const listed = new Set(uploads.map((u) => u.id));
    return [...added.filter((u) => !listed.has(u.id)), ...uploads];
  }, [added, uploads]);

  const shown = rows.map((u) => ({ upload: u, view: effectiveStatus(u, live[u.id], transfers[u.id]) }));
  const sending = Object.values(transfers).some((t) => t.state === "sending");
  const processing = shown.some(({ view }) => view.status === "uploaded" || view.status === "ingesting");

  useLiveEvents(
    orgId,
    (e: LiveEvent) => {
      const { upload_id: id, status, step, reason } = e;
      if (e.type !== "ingest.status" || typeof id !== "string" || typeof status !== "string") return;
      setLive((prev) => ({
        ...prev,
        [id]: { status, step: typeof step === "string" ? step : undefined, reason: typeof reason === "string" ? reason : undefined },
      }));
      if (isTerminal(status)) router.refresh();
    },
    realtimeUrl,
  );

  // Fallback while something is being processed, in case the socket is down.
  useEffect(() => {
    if (!processing) return;
    const id = setInterval(() => router.refresh(), POLL_MS);
    return () => clearInterval(id);
  }, [processing, router]);

  // Leaving the page while a transfer runs would stop it.
  useEffect(() => {
    if (!sending) return;
    const warn = (e: BeforeUnloadEvent) => e.preventDefault();
    window.addEventListener("beforeunload", warn);
    return () => window.removeEventListener("beforeunload", warn);
  }, [sending]);

  const update = (id: string, patch: Partial<Transfer>) =>
    setTransfers((prev) => {
      const current = prev[id];
      return current ? { ...prev, [id]: { ...current, ...patch } } : prev;
    });

  async function sendOne(file: File) {
    if (file.size === 0) {
      setProblems((p) => [...p, `${file.name}: ${REASONS.EMPTY_FILE?.title ?? "File is empty"}.`]);
      return;
    }
    const started = await start({ filename: file.name, size: file.size, contentType: file.type || undefined });
    if (!started.ok) {
      setProblems((p) => [...p, `${file.name}: ${started.error}`]);
      return;
    }
    const id = started.upload.id;
    setAdded((prev) => [started.upload, ...prev]);
    setTransfers((prev) => ({ ...prev, [id]: { sent: 0, size: file.size, state: "sending" } }));
    const upload = new TusUpload(file, {
      endpoint: started.tusUrl,
      metadata: { ticket: started.ticket },
      retryDelays: RETRY_DELAYS,
      storeFingerprintForResuming: false,
      onProgress: (sent) => update(id, { sent }),
      onSuccess: () => {
        active.current.delete(id);
        update(id, { sent: file.size, state: "sent" });
        router.refresh();
      },
      onError: () => update(id, { state: "stopped" }),
    });
    active.current.set(id, upload);
    upload.start();
  }

  async function send(files: FileList | File[]) {
    setProblems([]);
    for (const file of Array.from(files)) await sendOne(file);
  }

  function resume(id: string) {
    const upload = active.current.get(id);
    if (!upload) return;
    update(id, { state: "sending" });
    upload.start(); // continues from the last offset the server confirmed
  }

  async function cancel(id: string) {
    const upload = active.current.get(id);
    if (!upload) return;
    active.current.delete(id);
    setTransfers((prev) => {
      const { [id]: _gone, ...rest } = prev;
      return rest;
    });
    await upload.abort(true).catch(() => undefined); // terminate: tusd tells control-api, which marks it cancelled
    router.refresh();
  }

  async function processAnyway(id: string) {
    const result = await reingest(id);
    if (!result.ok) {
      setProblems([result.error]);
      return;
    }
    setLive((prev) => {
      const { [id]: _old, ...rest } = prev;
      return rest;
    });
    router.refresh();
  }

  return (
    <div className="flex flex-col gap-6">
      {canWrite ? (
        <div
          onDragOver={(e) => {
            e.preventDefault();
            setDragging(true);
          }}
          onDragLeave={() => setDragging(false)}
          onDrop={(e) => {
            e.preventDefault();
            setDragging(false);
            void send(e.dataTransfer.files);
          }}
          data-testid="dropzone"
          className={cn(
            "flex flex-col items-center gap-3 rounded-lg border-2 border-dashed border-border px-6 py-10 text-center",
            dragging && "border-primary bg-accent",
          )}
        >
          <p className="font-medium">Drop files here</p>
          <p className="max-w-lg text-sm text-muted-foreground">
            Spreadsheets (.xlsx, .xls, .ods), CSV and other delimited text, reports printed to a file. Every file is
            checked for viruses first, and the original is kept exactly as you sent it.
          </p>
          <Button type="button" onClick={() => input.current?.click()}>
            Choose files
          </Button>
          <input
            ref={input}
            type="file"
            multiple
            hidden
            aria-label="Choose files to upload"
            onChange={(e) => {
              const files = e.target.files ? Array.from(e.target.files) : [];
              e.target.value = "";
              void send(files);
            }}
          />
        </div>
      ) : (
        <Notice>Your role can see uploads but not add files. An owner, admin or data manager can upload them.</Notice>
      )}

      {problems.length > 0 ? (
        <Notice tone="danger">
          <ul className="flex flex-col gap-1">
            {problems.map((p, i) => (
              <li key={`${p}-${i}`}>{p}</li>
            ))}
          </ul>
        </Notice>
      ) : null}

      {shown.length === 0 ? (
        <EmptyState title="No files yet" description="Files you upload appear here while they are checked and read." />
      ) : (
        <Table aria-label="Uploads">
          <THead>
            <TR>
              <TH>File</TH>
              <TH>Size</TH>
              <TH>Status</TH>
              <TH>Added</TH>
              <TH>
                <span className="sr-only">Actions</span>
              </TH>
            </TR>
          </THead>
          <TBody>
            {shown.map(({ upload, view }) => {
              const transfer = transfers[upload.id];
              const label = statusLabel(view.status);
              const reason = reasonText(view.reason);
              const step = view.status === "ingesting" ? stepLabel(view.step) : undefined;
              return (
                <TR key={upload.id}>
                  <TD className="max-w-xs" title={upload.filename}>
                    <p className="truncate font-medium">{upload.filename}</p>
                    {channelLabel(upload.channel) ? (
                      <p className="text-xs text-muted-foreground">{channelLabel(upload.channel)}</p>
                    ) : null}
                  </TD>
                  <TD className="whitespace-nowrap">{formatBytes(upload.size ?? upload.declared_size)}</TD>
                  <TD>
                    <div className="flex flex-col gap-1">
                      <div className="flex items-center gap-2">
                        <Badge tone={label.tone}>{label.label}</Badge>
                        {step ? <span className="text-xs text-muted-foreground">{step}…</span> : null}
                      </div>
                      {transfer && transfer.state !== "sent" && view.status === "uploading" ? (
                        <TransferProgress transfer={transfer} />
                      ) : null}
                      {reason ? (
                        <p className="max-w-md text-xs text-muted-foreground">
                          <span className="font-medium text-foreground">{reason.title}.</span> {reason.help}
                        </p>
                      ) : null}
                      {view.status === "duplicate" ? (
                        <p className="max-w-md text-xs text-muted-foreground">Same content as a file received earlier, so it was not read again.</p>
                      ) : null}
                    </div>
                  </TD>
                  <TD className="whitespace-nowrap text-muted-foreground">{relativeTime(upload.created_at)}</TD>
                  <TD className="whitespace-nowrap text-right">
                    {transfer?.state === "stopped" && canWrite ? (
                      <Button type="button" size="sm" variant="outline" onClick={() => resume(upload.id)}>
                        Resume
                      </Button>
                    ) : null}
                    {transfer && transfer.state !== "sent" && canWrite ? (
                      <Button type="button" size="sm" variant="ghost" onClick={() => void cancel(upload.id)}>
                        Cancel
                      </Button>
                    ) : null}
                    {view.status === "duplicate" && canWrite ? (
                      <Button type="button" size="sm" variant="outline" onClick={() => void processAnyway(upload.id)}>
                        Process anyway
                      </Button>
                    ) : null}
                    {view.status === "ingested" && canViewDatasets ? (
                      <Button asChild size="sm" variant="ghost">
                        <Link href="/studio/datasets">View datasets</Link>
                      </Button>
                    ) : null}
                    {upload.sync_run_id && isTerminal(view.status) ? (
                      <Button asChild size="sm" variant="ghost">
                        <Link href={`/sources/${upload.source_id}/runs/${upload.sync_run_id}`}>Details</Link>
                      </Button>
                    ) : null}
                  </TD>
                </TR>
              );
            })}
          </TBody>
        </Table>
      )}

      {olderHref ? (
        <div className="flex justify-end">
          <Button asChild variant="outline" size="sm">
            <Link href={olderHref}>Older</Link>
          </Button>
        </div>
      ) : null}
    </div>
  );
}

function TransferProgress({ transfer }: { transfer: Transfer }) {
  const pct = transfer.size > 0 ? Math.min(100, Math.floor((transfer.sent / transfer.size) * 100)) : 0;
  return (
    <div className="flex items-center gap-2 text-xs text-muted-foreground">
      <progress className="h-1.5 w-32" max={100} value={pct} aria-label="Upload progress" />
      <span>{transfer.state === "stopped" ? "Interrupted. Resume to continue from where it stopped." : `${pct}%`}</span>
    </div>
  );
}
