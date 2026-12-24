import type { Source } from "@dcs/api-client";
import {
  Badge,
  Button,
  EmptyState,
  ForbiddenState,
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

import { ApiState } from "@/components/api-state";
import { LiveRefresh } from "@/components/shell/live";
import { call } from "@/lib/api";
import { signinNotice } from "@/lib/connectors";
import { requireContext } from "@/lib/context";
import { can } from "@/lib/org";
import { type FreshnessView, freshnessView, LISTED_CHANNELS, runStatus, sourceChannel, sourceStatus, sourceSummary } from "@/lib/sources";

export const metadata: Metadata = { title: "Data sources" };

const STATUSES = ["active", "paused"] as const;

function filterHref(channel?: string, status?: string): string {
  const qs = new URLSearchParams();
  if (channel) qs.set("channel", channel);
  if (status) qs.set("status", status);
  const s = qs.toString();
  return s ? `/sources?${s}` : "/sources";
}

function Chip({ href, active, children }: { href: string; active: boolean; children: React.ReactNode }) {
  return (
    <Link
      href={href}
      aria-current={active ? "true" : undefined}
      className={cn(
        "rounded-full border border-border px-3 py-1 text-xs hover:bg-muted",
        active && "border-primary bg-accent font-medium text-primary",
      )}
    >
      {children}
    </Link>
  );
}

/** A source's freshness (P4-T6a, ADR-0125): a synced source's as a badge, a file source's in words. */
function Freshness({ view }: { view: FreshnessView }) {
  if (view.tone === "neutral") return <span className="text-muted-foreground">{view.label}</span>;
  return (
    <span title={view.detail}>
      <Badge tone={view.tone}>{view.label}</Badge>
    </span>
  );
}

// S-01: every source with its status, last successful run, rows and recent problems (ADR-0039). A sign-in whose answer
// named no source lands here with `signin` (ADR-0122), which only picks fixed words.
export default async function SourcesPage({
  searchParams,
}: {
  searchParams: Promise<{ channel?: string; status?: string; signin?: string; reason?: string }>;
}) {
  const { membership } = await requireContext();
  if (!can(membership, "sources:read")) return <ForbiddenState />;
  const params = await searchParams;
  const channel = LISTED_CHANNELS.find((c) => c === params.channel);
  const status = STATUSES.find((s) => s === params.status);
  const qs = new URLSearchParams();
  if (channel) qs.set("channel", channel);
  if (status) qs.set("status", status);
  const result = await call<Source[]>(`/v1/sources${qs.size ? `?${qs}` : ""}`, { org: membership.org_id });
  if (!result.ok) return <ApiState result={result} returnTo="/sources" />;
  const sources = result.data;
  const filtered = Boolean(channel || status);
  const signin = signinNotice(params.signin, params.reason);

  return (
    <>
      <PageHeader
        title="Data sources"
        description="Where your data comes from, and how each source is doing."
        actions={
          can(membership, "sources:write") ? (
            <div className="flex flex-wrap gap-2">
              <Button asChild size="sm" variant="ghost">
                <Link href="/sources/catalog">Find your system</Link>
              </Button>
              <Button asChild size="sm" variant="outline">
                <Link href="/sources/new/api">Connect an app</Link>
              </Button>
              <Button asChild size="sm" variant="outline">
                <Link href="/sources/new/database">Connect a database</Link>
              </Button>
              <Button asChild size="sm" variant="outline">
                <Link href="/sources/bridge">Connect a computer</Link>
              </Button>
              <Button asChild size="sm">
                <Link href="/sources/upload">Add files</Link>
              </Button>
            </div>
          ) : undefined
        }
      />
      {signin ? (
        <div className="mb-4">
          <Notice tone={signin.tone}>
            <p className="font-medium">{signin.title}</p>
            <p className="mt-1">{signin.help}</p>
          </Notice>
        </div>
      ) : null}
      <LiveRefresh orgId={membership.org_id} events={["sync.status", "source.status", "bridge.agent", "ingestion.batch.committed"]} realtimeUrl={process.env.NEXT_PUBLIC_REALTIME_URL} />
      <div className="mb-4 flex flex-wrap items-center gap-2" aria-label="Filters">
        <Chip href={filterHref(undefined, status)} active={!channel}>
          All channels
        </Chip>
        {LISTED_CHANNELS.map((c) => (
          <Chip key={c} href={filterHref(c, status)} active={channel === c}>
            {sourceChannel(c).label}
          </Chip>
        ))}
        <span className="mx-2 h-4 w-px bg-border" aria-hidden />
        <Chip href={filterHref(channel, undefined)} active={!status}>
          Any status
        </Chip>
        {STATUSES.map((s) => (
          <Chip key={s} href={filterHref(channel, s)} active={status === s}>
            {sourceStatus(s).label}
          </Chip>
        ))}
      </div>
      {sources.length === 0 ? (
        <EmptyState
          title={filtered ? "No sources match" : "No sources yet"}
          description={
            filtered
              ? "Try another channel or status."
              : "A source appears when your first file arrives (upload one, send it by e-mail or drop it on the SFTP server) or when you connect an app, a database or an office computer."
          }
          action={
            !filtered && can(membership, "sources:write") ? (
              <Button asChild size="sm">
                <Link href="/sources/upload">Upload files</Link>
              </Button>
            ) : undefined
          }
        />
      ) : (
        <Table aria-label="Sources">
          <THead>
            <TR>
              <TH>Source</TH>
              <TH>Status</TH>
              <TH>Last sync</TH>
              <TH>Freshness</TH>
              <TH className="text-right">Rows</TH>
              <TH>Problems (7 days)</TH>
              <TH>Latest run</TH>
            </TR>
          </THead>
          <TBody>
            {sources.map((s) => {
              const st = sourceStatus(s.status);
              const last = s.last_run ? runStatus(s.last_run) : undefined;
              return (
                <TR key={s.id}>
                  <TD>
                    <Link href={`/sources/${s.id}`} className="font-medium text-primary hover:underline">
                      {s.name}
                    </Link>
                    <div className="text-xs text-muted-foreground">{sourceSummary(s)}</div>
                  </TD>
                  <TD>
                    <Badge tone={st.tone}>{st.label}</Badge>
                  </TD>
                  <TD>{s.last_success_at ? relativeTime(s.last_success_at) : <span className="text-muted-foreground">Never</span>}</TD>
                  <TD>
                    <Freshness view={freshnessView(s)} />
                  </TD>
                  <TD className="text-right tabular-nums">{formatNumber(s.rows)}</TD>
                  <TD>
                    {s.problems > 0 ? (
                      <Link href={`/sources/${s.id}?tab=history`}>
                        <Badge tone="danger">{formatNumber(s.problems)}</Badge>
                      </Link>
                    ) : (
                      <span className="text-muted-foreground">None</span>
                    )}
                  </TD>
                  <TD>
                    {s.last_run && last ? (
                      <Link href={`/sources/${s.id}/runs/${s.last_run.id}`} className="hover:underline">
                        <Badge tone={last.tone}>{last.label}</Badge>{" "}
                        <span className="text-xs text-muted-foreground">{relativeTime(s.last_run.created_at)}</span>
                      </Link>
                    ) : (
                      <span className="text-muted-foreground">No runs yet</span>
                    )}
                  </TD>
                </TR>
              );
            })}
          </TBody>
        </Table>
      )}
    </>
  );
}
