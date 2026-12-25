import type { DatasetList, Source, SourceRunDetail } from "@dcs/api-client";
import {
  Badge,
  Card,
  CardContent,
  CardHeader,
  CardTitle,
  ForbiddenState,
  formatDateTime,
  formatNumber,
  Notice,
  PageHeader,
  relativeTime,
  Table,
  TBody,
  TD,
  TH,
  THead,
  TR,
  cn,
} from "@dcs/ui";
import type { Metadata } from "next";
import Link from "next/link";
import { notFound } from "next/navigation";

import { ApiState } from "@/components/api-state";
import { LiveRefresh } from "@/components/shell/live";
import { RetryButton } from "@/components/sources/retry-button";
import { call } from "@/lib/api";
import { isFolder } from "@/lib/bridge";
import { requireContext } from "@/lib/context";
import { formatBytes, reasonText } from "@/lib/ingest";
import { can } from "@/lib/org";
import {
  isRunFinished,
  leftInFolder,
  logText,
  partWords,
  readsFile,
  readTables,
  runReason,
  type RunStep,
  runStatus,
  runSteps,
  streamStatus,
  type SyncStep,
  syncSteps,
  syncTotals,
  triggerLabel,
} from "@/lib/sources";

import { retryRun } from "../../../actions";

export const metadata: Metadata = { title: "Run" };

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

const STEP_STYLE: Record<RunStep["state"], { dot: string; text: string; label: string }> = {
  done: { dot: "bg-success", text: "", label: "done" },
  failed: { dot: "bg-destructive", text: "text-destructive", label: "stopped here" },
  current: { dot: "bg-primary animate-pulse", text: "font-medium", label: "in progress" },
  pending: { dot: "bg-border", text: "text-muted-foreground", label: "not started" },
  skipped: { dot: "bg-border", text: "text-muted-foreground line-through", label: "skipped" },
};

const ARCHIVE_LABELS: Record<string, string> = {
  entries: "Entries read",
  members: "Files inside",
  archives: "Archives inside",
  depth: "Deepest level",
  parsed: "Files that gave tables",
  handed: "Handed to the document readers",
};

interface Props {
  params: Promise<{ sourceId: string; runId: string }>;
}

// S-09: what happened to one received file, step by step, the tables it gave, and "run again" after a passing
// failure (ADR-0039). Counts and verdicts only: never the file's content. An API sync (P4-T9a) has its own steps and
// a line per stream: its pages, records and tables, why it failed, and how many warnings and errors it logged. A
// database's sync (P5-T8a) is the same, a line per table. A paired computer's sync (P5-T8b), like a drive's, ends by
// handing files over: each has a run of its own here, with a file's steps; but for a database's there (P5-T5b), whose
// tables are read as those of any other database.
export default async function RunPage({ params }: Props) {
  const { membership } = await requireContext();
  if (!can(membership, "sources:read")) return <ForbiddenState />;
  const { sourceId, runId } = await params;
  if (!UUID.test(sourceId) || !UUID.test(runId)) notFound();
  const org = membership.org_id;
  const result = await call<SourceRunDetail>(`/v1/sources/${sourceId}/runs/${runId}`, { org });
  if (!result.ok) return <ApiState result={result} returnTo={`/sources/${sourceId}/runs/${runId}`} />;
  const d = result.data;
  const canStudio = can(membership, "studio:read");
  const datasets =
    d.batch_id && canStudio
      ? await call<DatasetList>(`/v1/datasets?${new URLSearchParams({ batch_id: d.batch_id, limit: "200" })}`, {
          org,
          service: "data",
        })
      : undefined;
  const st = runStatus(d);
  const api = !readsFile(d, d.channel); // a sync, not one of the files it handed over
  const database = readTables(d);
  const bridge = d.channel === "bridge" && !database; // a computer's answer, handed over as files
  const part = partWords(d);
  const Parts = database ? "Tables" : "Streams";
  // a warehouse's reasons have words of their own (P5-T8c): which connector it is, the source says
  const stopped = d.channel === "database" && Boolean(d.reason || d.streams?.some((s) => s.reason));
  const source = stopped ? await call<Source>(`/v1/sources/${sourceId}`, { org }) : undefined;
  const connector = source?.ok ? source.data.database?.connector : undefined;
  const kind = d.bridge?.adapter ?? connector;
  const reason = runReason(d.reason, d.channel, kind);
  const folder = isFolder(d.bridge?.adapter);
  const left = leftInFolder(d.bridge);
  const steps: (RunStep | SyncStep)[] = api ? syncSteps(d, connector) : runSteps(d);
  const streams = d.streams ?? [];
  const totals = syncTotals(streams);
  const finished = isRunFinished(d.status);
  const quarantinedCounts = Object.entries((d.archive?.quarantined as Record<string, number> | undefined) ?? {});
  const unsupportedCounts = Object.entries((d.archive?.unsupported as Record<string, number> | undefined) ?? {});

  return (
    <>
      <nav aria-label="Breadcrumb" className="mb-2 flex gap-2 text-sm text-muted-foreground">
        <Link href="/sources" className="hover:underline">
          Data sources
        </Link>
        <span aria-hidden>/</span>
        <Link href={`/sources/${sourceId}?tab=history`} className="hover:underline">
          {d.source_name}
        </Link>
      </nav>
      <PageHeader
        title={api ? "Sync" : (d.filename ?? "Run")}
        description={`${triggerLabel(d, d.channel)} · ${formatDateTime(d.created_at)}${d.attempt > 1 ? ` · attempt ${d.attempt}` : ""}`}
        actions={
          <div className="flex items-start gap-3">
            <Badge tone={st.tone}>{st.label}</Badge>
            {d.retryable && can(membership, "sources:write") ? <RetryButton sourceId={sourceId} runId={d.id} retry={retryRun} /> : null}
          </div>
        }
      />
      {!finished ? (
        <LiveRefresh orgId={org} events={["ingest.status", "sync.status", "ingestion.batch.committed"]} realtimeUrl={process.env.NEXT_PUBLIC_REALTIME_URL} />
      ) : null}
      {reason && (d.status === "failed" || d.status === "quarantined") ? (
        <div className="mb-6">
          <Notice tone={d.status === "failed" ? "danger" : "warning"}>
            <p className="font-medium">{reason.title}</p>
            <p className="mt-1">{reason.help}</p>
            {d.retryable ? <p className="mt-1">The original is stored safely: running it again needs nothing sent again.</p> : null}
          </Notice>
        </div>
      ) : null}
      {api && d.status === "partial" ? (
        <div className="mb-6">
          <Notice tone="warning">
            {folder && reason ? (
              <>
                <p className="font-medium">{reason.title}</p>
                <p className="mt-1">{reason.help} DCS kept what it did read.</p>
              </>
            ) : d.files !== null ? (
              <>
                Part of it could not be read{reason ? `: ${reason.title.charAt(0).toLowerCase()}${reason.title.slice(1)}` : ""}. The
                rest was kept, and the next sync asks for what is missing.
              </>
            ) : (
              <>
                {totals.failed === 1 ? `One ${part.one}` : `${totals.failed} ${part.many}`} failed: the rest were read and recorded. The
                next sync tries the failed ones again from where they stopped.
              </>
            )}
          </Notice>
        </div>
      ) : null}
      {d.retry_of ? (
        <p className="mb-4 text-sm text-muted-foreground">
          This run repeats{" "}
          <Link href={`/sources/${sourceId}/runs/${d.retry_of}`} className="text-primary hover:underline">
            an earlier run
          </Link>{" "}
          of the same file.
        </p>
      ) : null}

      <div className="grid gap-4 lg:grid-cols-3">
        <Card className="lg:col-span-2">
          <CardHeader>
            <CardTitle>Timeline</CardTitle>
          </CardHeader>
          <CardContent>
            <ol className="flex flex-col gap-3" aria-label="Steps">
              {steps.map((s) => {
                const style = STEP_STYLE[s.state];
                return (
                  <li key={s.key} className="flex items-start gap-3 text-sm" data-state={s.state}>
                    <span className={cn("mt-1.5 h-2.5 w-2.5 shrink-0 rounded-full", style.dot)} aria-hidden />
                    <div>
                      <span className={style.text}>{s.label}</span>
                      <span className="sr-only"> ({style.label})</span>
                      {s.note ? <div className="text-xs text-muted-foreground">{s.note}</div> : null}
                    </div>
                  </li>
                );
              })}
            </ol>
            <p className="mt-4 text-xs text-muted-foreground">
              {d.started_at ? `Started ${relativeTime(d.started_at)}` : "Not started yet"}
              {d.finished_at ? ` · finished ${relativeTime(d.finished_at)}` : ""}
            </p>
          </CardContent>
        </Card>
        {api ? (
          <Card>
            <CardHeader>
              <CardTitle>The sync</CardTitle>
            </CardHeader>
            <CardContent>
              {bridge ? (
                <dl className="flex flex-col gap-3 text-sm">
                  <div>
                    <dt className="text-xs text-muted-foreground">Received from the computer</dt>
                    <dd className="tabular-nums">{formatBytes(d.size)}</dd>
                  </div>
                  <div>
                    <dt className="text-xs text-muted-foreground">Files handed over</dt>
                    <dd className="tabular-nums">{d.files !== null ? formatNumber(d.files) : "—"}</dd>
                  </div>
                  {left.length > 0 ? (
                    <div>
                      <dt className="text-xs text-muted-foreground">Left in the folder</dt>
                      {left.map((line) => (
                        <dd key={line}>{line}</dd>
                      ))}
                    </div>
                  ) : null}
                </dl>
              ) : (
              <dl className="flex flex-col gap-3 text-sm">
                <div>
                  <dt className="text-xs text-muted-foreground">{Parts} read</dt>
                  <dd className="tabular-nums">{streams.length ? `${formatNumber(totals.read)} of ${formatNumber(totals.streams)}` : "—"}</dd>
                </div>
                <div>
                  <dt className="text-xs text-muted-foreground">{database ? "Rows" : "Records"}</dt>
                  <dd className="tabular-nums">{streams.length ? formatNumber(totals.records) : "—"}</dd>
                </div>
                <div>
                  <dt className="text-xs text-muted-foreground">{database ? "Datasets" : "Tables"}</dt>
                  <dd className="tabular-nums">{d.datasets !== null ? formatNumber(d.datasets) : "—"}</dd>
                </div>
              </dl>
              )}
            </CardContent>
          </Card>
        ) : (
        <Card>
          <CardHeader>
            <CardTitle>The file</CardTitle>
          </CardHeader>
          <CardContent>
            <dl className="flex flex-col gap-3 text-sm">
              <div>
                <dt className="text-xs text-muted-foreground">Size</dt>
                <dd>{formatBytes(d.size)}</dd>
              </div>
              <div>
                <dt className="text-xs text-muted-foreground">Format</dt>
                <dd>{d.format ? `${d.format}${d.mime ? ` (${d.mime})` : ""}` : "—"}</dd>
              </div>
              {d.scan_engine ? (
                <div>
                  <dt className="text-xs text-muted-foreground">Virus scanner</dt>
                  <dd className="break-all">{d.scan_engine}</dd>
                </div>
              ) : null}
              <div>
                <dt className="text-xs text-muted-foreground">SHA-256 fingerprint</dt>
                <dd className="break-all font-mono text-xs" data-testid="sha256">
                  {d.sha256 ?? "—"}
                </dd>
              </div>
              {d.detail ? (
                <div>
                  <dt className="text-xs text-muted-foreground">Notes from the reader</dt>
                  <dd>{d.detail}</dd>
                </div>
              ) : null}
            </dl>
          </CardContent>
        </Card>
        )}
      </div>

      {api && !bridge && streams.length > 0 ? (
        <section className="mt-6" aria-labelledby="streams-heading">
          <h2 id="streams-heading" className="mb-3 text-lg font-semibold">
            {database ? "Tables read" : "Streams"}
          </h2>
          <Table aria-label={`${Parts} in this sync`}>
            <THead>
              <TR>
                <TH>{database ? "Table" : "Stream"}</TH>
                <TH>Status</TH>
                <TH className="text-right">Pages</TH>
                <TH className="text-right">{database ? "Rows" : "Records"}</TH>
                <TH className="text-right">{database ? "Datasets" : "Tables"}</TH>
                <TH>Notes</TH>
              </TR>
            </THead>
            <TBody>
              {streams.map((s) => {
                const sst = streamStatus(s.status);
                const notes = [runReason(s.reason, d.channel, kind)?.title, logText(s.logs)].filter(Boolean).join(" · ");
                return (
                  <TR key={s.name} data-stream={s.name}>
                    <TD className="font-medium">{s.name}</TD>
                    <TD>
                      <Badge tone={sst.tone}>{sst.label}</Badge>
                    </TD>
                    <TD className="text-right tabular-nums">{formatNumber(s.pages)}</TD>
                    <TD className="text-right tabular-nums">{formatNumber(s.records)}</TD>
                    <TD className="text-right tabular-nums">{formatNumber(s.tables)}</TD>
                    <TD className="text-muted-foreground">{notes || "—"}</TD>
                  </TR>
                );
              })}
            </TBody>
          </Table>
        </section>
      ) : null}

      {d.archive ? (
        <Card className="mt-4">
          <CardHeader>
            <CardTitle>Inside the archive</CardTitle>
          </CardHeader>
          <CardContent className="text-sm">
            <dl className="grid grid-cols-2 gap-3 md:grid-cols-3">
              {Object.entries(ARCHIVE_LABELS)
                .filter(([key]) => typeof d.archive?.[key] === "number")
                .map(([key, label]) => (
                  <div key={key}>
                    <dt className="text-xs text-muted-foreground">{label}</dt>
                    <dd className="font-medium tabular-nums">{formatNumber(d.archive?.[key] as number)}</dd>
                  </div>
                ))}
            </dl>
            {quarantinedCounts.length > 0 ? (
              <ul className="mt-3 list-disc pl-5">
                {quarantinedCounts.map(([code, n]) => (
                  <li key={code}>
                    {formatNumber(n)} not read: {reasonText(code)?.title}
                  </li>
                ))}
              </ul>
            ) : null}
            {unsupportedCounts.length > 0 ? (
              <ul className="mt-1 list-disc pl-5">
                {unsupportedCounts.map(([format, n]) => (
                  <li key={format}>
                    {formatNumber(n)} in a format we can&apos;t read yet ({format})
                  </li>
                ))}
              </ul>
            ) : null}
          </CardContent>
        </Card>
      ) : null}

      <section className="mt-6" aria-labelledby="tables-heading">
        <h2 id="tables-heading" className="mb-3 text-lg font-semibold">
          {database ? "Datasets from this run" : "Tables from this run"}
        </h2>
        {d.files ? (
          <p className="text-sm text-muted-foreground">
            What this sync brought is read in {d.files === 1 ? "a run" : "runs"} of its own:{" "}
            <Link href={`/sources/${sourceId}?tab=history`} className="text-primary hover:underline">
              see the sync history
            </Link>
            .
          </p>
        ) : !d.batch_id ? (
          <p className="text-sm text-muted-foreground">{finished ? "This run gave no tables." : "Tables appear when the run finishes."}</p>
        ) : !canStudio ? (
          <Notice>Your role cannot open datasets.</Notice>
        ) : datasets && !datasets.ok ? (
          <ApiState result={datasets} returnTo={`/sources/${sourceId}/runs/${runId}`} />
        ) : datasets && datasets.data.items.length > 0 ? (
          <Table aria-label="Tables from this run">
            <THead>
              <TR>
                <TH>Table</TH>
                <TH className="text-right">Rows</TH>
                <TH className="text-right">Columns</TH>
              </TR>
            </THead>
            <TBody>
              {datasets.data.items.map((t) => (
                <TR key={t.id}>
                  <TD>
                    <Link href={`/studio/datasets/${t.id}`} className="font-medium text-primary hover:underline">
                      {t.name}
                    </Link>
                  </TD>
                  <TD className="text-right tabular-nums">{formatNumber(t.row_count)}</TD>
                  <TD className="text-right tabular-nums">{formatNumber(t.column_count)}</TD>
                </TR>
              ))}
            </TBody>
          </Table>
        ) : (
          <p className="text-sm text-muted-foreground">No tables recorded for this run.</p>
        )}
      </section>
    </>
  );
}
