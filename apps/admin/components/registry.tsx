/**
 * M-04 connector registry (SPEC §9.3, ADR-0132): the catalog's entries with their evidence, versions and health, and
 * the names organisations typed that the catalog did not know. Every word here is data: React escapes it.
 */
import { Badge, EmptyState, formatDateTime, relativeTime, Table, TBody, TD, TH, THead, TR } from "@dcs/ui";
import Link from "next/link";

import { TriageForm } from "@/components/registry-forms";
import {
  type Candidate,
  CANDIDATE_TONE,
  type CandidateStatus,
  COVERAGE_TONE,
  entryHref,
  type Health,
  healthLabel,
  healthTone,
  type RegistryEntry,
  triageActions,
} from "@/lib/registry";

export function HealthBadge({ health }: { health: Health | null | undefined }) {
  return <Badge tone={healthTone(health)}>{healthLabel(health)}</Badge>;
}

export function RegistryTable({ entries }: { entries: RegistryEntry[] }) {
  if (!entries.length) return <EmptyState title="No entries" description="Nothing in the catalog matches these filters." />;
  return (
    <Table aria-label="Catalog entries">
      <THead>
        <TR>
          <TH>System</TH>
          <TH>API coverage</TH>
          <TH>Connector</TH>
          <TH>Last 7 days</TH>
          <TH>State</TH>
        </TR>
      </THead>
      <TBody>
        {entries.map((e) => {
          const active = e.versions.find((v) => v.status === "active");
          return (
            <TR key={e.id}>
              <TD>
                <Link href={entryHref(e.id)} className="font-medium hover:underline">
                  {e.display_name}
                </Link>
                <p className="font-mono text-xs text-muted-foreground">{e.id}</p>
              </TD>
              <TD>
                <Badge tone={COVERAGE_TONE[e.coverage] ?? "neutral"}>{e.coverage}</Badge>
                {e.verified_source === null ? <p className="text-xs text-muted-foreground">Hypothesis</p> : null}
              </TD>
              <TD className="text-sm">{e.connector ? `${e.connector}${active ? ` ${active.version}` : " (not shipped)"}` : "—"}</TD>
              <TD>
                <HealthBadge health={e.health} />
              </TD>
              <TD className="space-x-1">
                {e.enabled ? null : <Badge tone="warning">Disabled</Badge>}
                {e.in_release ? null : <Badge tone="neutral">Not in this release</Badge>}
                {e.rate_per_second !== null ? <Badge tone="primary">{`${e.rate_per_second}/s`}</Badge> : null}
              </TD>
            </TR>
          );
        })}
      </TBody>
    </Table>
  );
}

/** The seed's research data and its evidence: changed only by a pull request with the evidence (plan D11). */
export function Evidence({ entry }: { entry: RegistryEntry }) {
  return (
    <dl className="grid grid-cols-[10rem_1fr] gap-x-4 gap-y-2 text-sm">
      <dt className="text-muted-foreground">Categories</dt>
      <dd>{entry.categories.join(", ")}</dd>
      <dt className="text-muted-foreground">Deployment</dt>
      <dd>{entry.deployment}</dd>
      <dt className="text-muted-foreground">API coverage</dt>
      <dd>
        <Badge tone={COVERAGE_TONE[entry.coverage] ?? "neutral"}>{entry.coverage}</Badge>
      </dd>
      <dt className="text-muted-foreground">Evidence</dt>
      <dd>
        {entry.verified_source ? (
          <>
            <a href={entry.verified_source} rel="noreferrer noopener" target="_blank" className="break-all text-primary hover:underline">
              {entry.verified_source}
            </a>
            <span className="text-muted-foreground">{entry.verified_at ? `, checked ${entry.verified_at}` : null}</span>
          </>
        ) : (
          "None: a hypothesis, not yet checked against the vendor's pages"
        )}
      </dd>
      <dt className="text-muted-foreground">In this release</dt>
      <dd>{entry.in_release ? "Yes" : "No: a later release dropped its seed; what names it still resolves"}</dd>
    </dl>
  );
}

export function Versions({ entry }: { entry: RegistryEntry }) {
  if (!entry.connector) return <p className="text-sm text-muted-foreground">The seed names no connector.</p>;
  if (!entry.versions.length)
    return <p className="text-sm text-muted-foreground">{`The seed names ${entry.connector}, which this deployment does not ship.`}</p>;
  return (
    <Table aria-label="Connector versions">
      <THead>
        <TR>
          <TH>Version</TH>
          <TH>Status</TH>
          <TH>Released</TH>
        </TR>
      </THead>
      <TBody>
        {entry.versions.map((v) => (
          <TR key={v.version}>
            <TD className="font-mono">{v.version}</TD>
            <TD>
              <Badge tone={v.status === "active" ? "success" : "neutral"}>{v.status}</Badge>
            </TD>
            <TD title={formatDateTime(v.released_at)}>{relativeTime(v.released_at)}</TD>
          </TR>
        ))}
      </TBody>
    </Table>
  );
}

export function HealthView({ health }: { health: Health | null }) {
  if (!health) return <p className="text-sm text-muted-foreground">No connector: nothing syncs from it.</p>;
  const reasons = Object.entries(health.reasons);
  return (
    <div className="space-y-3 text-sm">
      <HealthBadge health={health} />
      <dl className="grid grid-cols-4 gap-2">
        {[
          ["Syncs", health.runs],
          ["Succeeded", health.succeeded],
          ["Partial", health.partial],
          ["Failed", health.failed],
        ].map(([label, n]) => (
          <div key={label} className="rounded-md border border-border p-2">
            <dt className="text-xs text-muted-foreground">{label}</dt>
            <dd className="text-lg font-semibold tabular-nums">{n}</dd>
          </div>
        ))}
      </dl>
      {reasons.length ? (
        <ul aria-label="Reasons" className="space-y-1">
          {reasons.map(([code, n]) => (
            <li key={code} className="flex justify-between">
              <span className="font-mono">{code}</span>
              <span className="tabular-nums">{n}</span>
            </li>
          ))}
        </ul>
      ) : null}
      {health.last_run_at ? <p className="text-muted-foreground">Last sync finished {relativeTime(health.last_run_at)}.</p> : null}
      <p className="text-xs text-muted-foreground">Every organisation&apos;s API syncs of this connector, as counts and reason codes.</p>
    </div>
  );
}

export function CandidateTable({ candidates, canWrite }: { candidates: Candidate[]; canWrite: boolean }) {
  if (!candidates.length) return <EmptyState title="No names here" description="No organisation typed a name the catalog did not know." />;
  return (
    <Table aria-label="Candidates">
      <THead>
        <TR>
          <TH>Name typed</TH>
          <TH className="text-right">Organisations</TH>
          <TH>Suggested</TH>
          <TH>Status</TH>
          <TH>Last typed</TH>
          {canWrite ? <TH>Triage</TH> : null}
        </TR>
      </THead>
      <TBody>
        {candidates.map((c) => (
          <TR key={c.name_key}>
            <TD>
              <span className="font-medium">{c.raw_name}</span>
              <p className="font-mono text-xs text-muted-foreground">{c.name_key}</p>
            </TD>
            <TD className="text-right tabular-nums">{c.organisations}</TD>
            <TD>{c.guess ? <Link href={entryHref(c.guess)} className="font-mono text-sm hover:underline">{c.guess}</Link> : "—"}</TD>
            <TD>
              <Badge tone={CANDIDATE_TONE[c.status as CandidateStatus] ?? "neutral"}>{c.status}</Badge>
            </TD>
            <TD title={formatDateTime(c.last_seen)}>{relativeTime(c.last_seen)}</TD>
            {canWrite ? (
              <TD>
                <TriageForm candidate={c} actions={triageActions(c.status)} />
              </TD>
            ) : null}
          </TR>
        ))}
      </TBody>
    </Table>
  );
}
