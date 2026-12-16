/**
 * M-09 tool registry (SPEC §7.2, ADR-0085, ADR-0110, ADR-0111, ADR-0112): every tool, one tool's versions, and one
 * version with its image, manifest and contract-test report. A tool's words are text: React escapes them.
 */
import { Badge, EmptyState, formatDateTime, relativeTime, Table, TBody, TD, TH, THead, TR } from "@dcs/ui";
import Link from "next/link";

import {
  caseLabel,
  type ContractReport,
  imageFacts,
  outcomeLabel,
  REPORT_LABEL,
  REPORT_TONE,
  reportState,
  type Setting,
  statusLabel,
  statusTone,
  type ToolRow,
  toolHref,
  type VersionRow,
  versionHref,
} from "@/lib/tools";

export function Status({ status }: { status: string }) {
  return <Badge tone={statusTone(status)}>{statusLabel(status)}</Badge>;
}

export function ToolTable({ tools }: { tools: ToolRow[] }) {
  if (!tools.length) return <EmptyState title="No tools yet" description="Import a version by its image digest to add one." />;
  return (
    <Table aria-label="Tools">
      <THead>
        <TR>
          <TH>Tool</TH>
          <TH>Status</TH>
          <TH>Published</TH>
          <TH>Newest</TH>
          <TH className="text-right">Versions</TH>
        </TR>
      </THead>
      <TBody>
        {tools.map((t) => (
          <TR key={t.id}>
            <TD>
              <Link href={toolHref(t.id)} className="font-medium hover:underline">
                {t.name}
              </Link>
              <p className="font-mono text-xs text-muted-foreground">{t.id}</p>
              <p className="text-xs text-muted-foreground">
                {t.category}
                {t.kind ? ` · ${t.kind}` : ""}
              </p>
            </TD>
            <TD>
              <Status status={t.status} />
            </TD>
            <TD className="font-mono">{t.latest_version ?? <span className="text-muted-foreground">none</span>}</TD>
            <TD className="font-mono">{t.newest_version ?? "none"}</TD>
            <TD className="text-right tabular-nums">{t.version_count}</TD>
          </TR>
        ))}
      </TBody>
    </Table>
  );
}

export function VersionTable({ toolId, versions }: { toolId: string; versions: VersionRow[] }) {
  if (!versions.length) return <EmptyState title="No versions" />;
  return (
    <Table aria-label="Versions">
      <THead>
        <TR>
          <TH>Version</TH>
          <TH>Status</TH>
          <TH>Imported</TH>
          <TH>Published</TH>
          <TH>Digest</TH>
        </TR>
      </THead>
      <TBody>
        {versions.map((v) => (
          <TR key={v.id}>
            <TD>
              <Link href={versionHref(toolId, v.version)} className="font-mono font-medium hover:underline">
                {v.version}
              </Link>
            </TD>
            <TD>
              <Status status={v.status} />
            </TD>
            <TD title={v.imported_at}>
              {relativeTime(v.imported_at)}
              <p className="text-xs text-muted-foreground">{v.imported_by}</p>
            </TD>
            <TD title={v.published_at ?? undefined}>{v.published_at ? relativeTime(v.published_at) : <span className="text-muted-foreground">no</span>}</TD>
            <TD className="font-mono text-xs" title={v.image_digest}>
              {v.image_digest.slice(0, 19)}…
            </TD>
          </TR>
        ))}
      </TBody>
    </Table>
  );
}

export function ReportBadge({ contractTest }: { contractTest: unknown }) {
  const state = reportState(contractTest);
  return <Badge tone={REPORT_TONE[state]}>{REPORT_LABEL[state]}</Badge>;
}

/** The suite's report (ADR-0111): each case, its outcome, what broke it and the few lines it kept. */
export function ContractReportView({ report }: { report: ContractReport | null }) {
  if (!report) return <EmptyState title="No report yet" description="The contract test runs in the sandbox after the import. Its report appears here." />;
  return (
    <div className="space-y-3">
      <p className="text-sm text-muted-foreground">
        Suite {report.suite_version} · ERI {report.eri_version}
      </p>
      <Table aria-label="Contract-test cases">
        <THead>
          <TR>
            <TH>Case</TH>
            <TH>Outcome</TH>
            <TH>What it found</TH>
            <TH className="text-right">Seconds</TH>
          </TR>
        </THead>
        <TBody>
          {report.cases.map((c) => (
            <TR key={c.case}>
              <TD className="font-medium">{caseLabel(c.case)}</TD>
              <TD>
                <Badge tone={c.passed ? "success" : "danger"}>{outcomeLabel(c.outcome)}</Badge>
              </TD>
              <TD>
                {c.errors.length || c.notes.length ? (
                  <ul className="space-y-1 text-sm">
                    {c.errors.map((e, i) => (
                      <li key={`e${i}`} className="text-destructive">
                        {e}
                      </li>
                    ))}
                    {c.notes.map((n, i) => (
                      <li key={`n${i}`} className="font-mono text-xs text-muted-foreground">
                        {n}
                      </li>
                    ))}
                  </ul>
                ) : (
                  <span className="text-muted-foreground">nothing</span>
                )}
              </TD>
              <TD className="text-right tabular-nums">{c.seconds === null ? "" : c.seconds.toFixed(1)}</TD>
            </TR>
          ))}
        </TBody>
      </Table>
    </div>
  );
}

export function Facts({ rows }: { rows: [string, string][] }) {
  return (
    <dl className="grid grid-cols-[max-content_1fr] gap-x-4 gap-y-1 text-sm">
      {rows.map(([label, value]) => (
        <div key={label} className="contents">
          <dt className="text-muted-foreground">{label}</dt>
          <dd className="break-all font-mono text-xs leading-5">{value}</dd>
        </div>
      ))}
    </dl>
  );
}

export function ImageFacts({ image, digest, repository }: { image: Record<string, unknown>; digest: string; repository: string }) {
  return <Facts rows={[["Repository", repository], ["Digest", digest], ...imageFacts(image)]} />;
}

/** The manifest as the image carries it: JSON, as text. */
export function ManifestView({ manifest }: { manifest: Record<string, unknown> }) {
  return <pre className="max-h-[32rem] overflow-auto rounded-md bg-muted p-3 font-mono text-xs leading-5">{JSON.stringify(manifest, null, 2)}</pre>;
}

/** The Engine bay's assessment thresholds (§7.3), which say whether a tool is offered and may be primary. */
export function Thresholds({ settings }: { settings: Setting[] }) {
  if (!settings.length) return null;
  return (
    <dl className="grid grid-cols-[1fr_max-content] gap-x-4 gap-y-2 text-sm">
      {settings.map((s) => (
        <div key={s.key} className="contents">
          <dt>{s.label}</dt>
          <dd className="font-medium tabular-nums">{String(s.value)}%</dd>
        </div>
      ))}
    </dl>
  );
}

export function when(iso: string | null | undefined): string {
  return iso ? formatDateTime(iso) : "never";
}
