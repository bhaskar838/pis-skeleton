/**
 * T-05's account of one run (P3-T8a2, ADR-0090): its status and what it means, its progress while it runs, its
 * parameters, the files and proposals it kept, and the tool's other runs. A tool's own words (progress and result
 * messages, log lines) are shown as text. Stored files download through this app's route (P3-T7c2, ADR-0102).
 */
import type { RunActionProposal, RunArtifact, RunLogs, ToolRunDetail, ToolRunSummary } from "@dcs/api-client";
import {
  Badge,
  Card,
  CardContent,
  CardHeader,
  CardTitle,
  formatDateTime,
  formatNumber,
  Notice,
  relativeTime,
  Table,
  TBody,
  TD,
  TH,
  THead,
  TR,
} from "@dcs/ui";
import Link from "next/link";

import {
  downloadHref,
  durationText,
  isActive,
  levelTone,
  logTime,
  paramRows,
  reasonText,
  runHref,
  statusView,
  triggerText,
} from "@/lib/toolkit";

export function StatusBadge({ status }: { status: string }) {
  const view = statusView(status);
  return <Badge tone={view.tone}>{view.label}</Badge>;
}

export function RunSummary({ run }: { run: ToolRunDetail }) {
  const reason = reasonText(run.failure);
  const facts: [string, string][] = [
    ["Version", run.version],
    ["Started", run.started_at ? formatDateTime(run.started_at) : "Not yet"],
    ["Took", durationText(run.seconds) ?? "—"],
    ["Attempt", String(run.attempt)],
    ["Asked", `${relativeTime(run.requested_at)}, ${triggerText(run.trigger)}`],
  ];
  return (
    <Card>
      <CardHeader>
        <div className="flex items-center gap-3">
          <CardTitle>This run</CardTitle>
          <StatusBadge status={run.status} />
        </div>
      </CardHeader>
      <CardContent className="space-y-4">
        {isActive(run.status) ? (
          <div className="space-y-1" aria-live="polite">
            <div
              className="h-2 w-full overflow-hidden rounded-full bg-muted"
              role="progressbar"
              aria-valuemin={0}
              aria-valuemax={100}
              aria-valuenow={run.progress_pct ?? 0}
            >
              <div className="h-full bg-primary transition-all" style={{ width: `${run.progress_pct ?? 0}%` }} />
            </div>
            <p className="text-xs text-muted-foreground">
              {run.status === "queued" ? "Waiting for a sandbox." : `${run.progress_pct ?? 0} %`}
              {run.progress_msg ? <> · “{run.progress_msg}”</> : null}
            </p>
          </div>
        ) : null}
        {reason ? <Notice tone={run.status === "needs_data" ? "warning" : "danger"}>{reason}</Notice> : null}
        {run.status === "needs_data" ? (
          <Notice tone="warning">
            <p>The tool needs more of your data before it can answer.</p>
            {run.result_message ? <p className="mt-1">“{run.result_message}”</p> : null}
          </Notice>
        ) : null}
        <dl className="grid grid-cols-[max-content_1fr] gap-x-6 gap-y-1 text-sm">
          {facts.map(([label, value]) => (
            <div key={label} className="contents">
              <dt className="text-muted-foreground">{label}</dt>
              <dd>{value}</dd>
            </div>
          ))}
        </dl>
        <Params params={run.params} />
      </CardContent>
    </Card>
  );
}

function Params({ params }: { params: Record<string, unknown> }) {
  const rows = paramRows(params);
  if (rows.length === 0) return <p className="text-sm text-muted-foreground">Run with the tool&apos;s default parameters.</p>;
  return (
    <div>
      <p className="mb-1 text-sm font-medium">Parameters</p>
      <dl className="grid grid-cols-[max-content_1fr] gap-x-6 gap-y-1 text-sm">
        {rows.map(([key, value]) => (
          <div key={key} className="contents">
            <dt className="font-mono text-xs text-muted-foreground">{key}</dt>
            <dd className="font-mono text-xs">{value}</dd>
          </div>
        ))}
      </dl>
    </div>
  );
}

export function KeptFiles({ runId, artifacts }: { runId: string; artifacts: RunArtifact[] }) {
  if (artifacts.length === 0) return null;
  const missing = artifacts.some((a) => !a.downloadable);
  return (
    <Card>
      <CardHeader>
        <CardTitle>Files</CardTitle>
      </CardHeader>
      <CardContent>
        <Table>
          <THead>
            <TR>
              <TH>File</TH>
              <TH>Kind</TH>
              <TH>Size</TH>
              <TH>
                <span className="sr-only">Download</span>
              </TH>
            </TR>
          </THead>
          <TBody>
            {artifacts.map((a) => (
              <TR key={a.key}>
                <TD>{a.title ?? a.file}</TD>
                <TD>{a.kind}</TD>
                <TD className="tabular-nums">{a.bytes === null ? "—" : `${formatNumber(a.bytes)} bytes`}</TD>
                <TD className="text-right">
                  {a.downloadable ? (
                    <a
                      href={downloadHref(runId, a.key)}
                      download={a.file}
                      className="text-sm font-medium text-primary underline-offset-4 hover:underline"
                    >
                      Download<span className="sr-only"> {a.file}</span>
                    </a>
                  ) : null}
                </TD>
              </TR>
            ))}
          </TBody>
        </Table>
        {missing ? (
          <p className="mt-2 text-xs text-muted-foreground">
            A file without a download link could not be kept; the run&apos;s figures above are complete.
          </p>
        ) : null}
      </CardContent>
    </Card>
  );
}

/** The latest attempt's log lines (people who manage tools only): the tool's own words, as text. */
export function RunLog({ logs }: { logs: RunLogs }) {
  return (
    <Card>
      <CardHeader>
        <CardTitle>Log</CardTitle>
        <p className="text-sm text-muted-foreground">
          What the tool wrote during attempt {logs.attempt}, in its own words. Times are UTC.
        </p>
      </CardHeader>
      <CardContent className="space-y-2">
        {logs.lines.length === 0 ? (
          <p className="text-sm text-muted-foreground">The tool wrote no log lines.</p>
        ) : (
          <ol className="max-h-96 space-y-1 overflow-y-auto rounded-md border bg-muted/40 p-3 font-mono text-xs">
            {logs.lines.map((line) => (
              <li key={line.seq} className="grid grid-cols-[max-content_max-content_1fr] items-start gap-3">
                <time dateTime={line.logged_at} className="tabular-nums text-muted-foreground">
                  {logTime(line.logged_at)}
                </time>
                <Badge tone={levelTone(line.level)}>{line.level}</Badge>
                <span className="whitespace-pre-wrap break-words">{line.msg}</span>
              </li>
            ))}
          </ol>
        )}
        {logs.dropped > 0 ? (
          <p className="text-xs text-muted-foreground">
            {formatNumber(logs.dropped)} more {logs.dropped === 1 ? "line was" : "lines were"} not kept: an attempt keeps
            its first {formatNumber(logs.lines.length)}.
          </p>
        ) : null}
      </CardContent>
    </Card>
  );
}

export function Proposals({ proposals }: { proposals: RunActionProposal[] }) {
  if (proposals.length === 0) return null;
  return (
    <Card>
      <CardHeader>
        <CardTitle>Proposed actions</CardTitle>
      </CardHeader>
      <CardContent className="space-y-2">
        {proposals.map((p) => (
          <div key={p.id} className="flex items-center justify-between gap-4 rounded-md border px-3 py-2 text-sm">
            <span>{p.title}</span>
            <span className="flex items-center gap-2 text-xs text-muted-foreground">
              level {p.governance_level}
              <Badge tone={p.status === "open" ? "primary" : "neutral"}>{p.status}</Badge>
            </span>
          </div>
        ))}
        <p className="text-xs text-muted-foreground">
          Proposals are never carried out on their own. Approving them arrives in a later release.
        </p>
      </CardContent>
    </Card>
  );
}

export function RunHistory({ toolId, runs, current }: { toolId: string; runs: ToolRunSummary[]; current: string }) {
  return (
    <Card>
      <CardHeader>
        <CardTitle>Runs of this tool</CardTitle>
      </CardHeader>
      <CardContent>
        <ol className="space-y-1 text-sm">
          {runs.map((r) => (
            <li key={r.id} className="flex items-center justify-between gap-2">
              {r.id === current ? (
                <span className="font-medium" aria-current="page">
                  {relativeTime(r.requested_at)}
                </span>
              ) : (
                <Link href={runHref(toolId, r.id)} className="hover:underline">
                  {relativeTime(r.requested_at)}
                </Link>
              )}
              <StatusBadge status={r.status} />
            </li>
          ))}
        </ol>
      </CardContent>
    </Card>
  );
}
