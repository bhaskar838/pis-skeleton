import type { DatasetList, Source, SourceRunPage } from "@dcs/api-client";
import {
  Badge,
  Button,
  Card,
  CardContent,
  CardHeader,
  CardTitle,
  EmptyState,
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
import { SourceSettings } from "@/components/sources/source-settings";
import { call } from "@/lib/api";
import { requireContext } from "@/lib/context";
import { parserLabel, reasonText } from "@/lib/ingest";
import { can } from "@/lib/org";
import { runStatus, sourceChannel, sourceStatus, triggerLabel } from "@/lib/sources";

import { updateSource } from "../actions";

export const metadata: Metadata = { title: "Source" };

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
const TABS = [
  { id: "overview", label: "Overview" },
  { id: "tables", label: "Tables" },
  { id: "history", label: "Sync history" },
  { id: "settings", label: "Settings" },
] as const;
type Tab = (typeof TABS)[number]["id"];

interface Props {
  params: Promise<{ sourceId: string }>;
  searchParams: Promise<{ tab?: string; cursor?: string }>;
}

// S-08 (file-source variant, ADR-0039): overview, the tables it brought in, its runs and its settings. Files arrive
// when they are sent, so there is no schedule tab; schema drift arrives with Phase 7.
export default async function SourcePage({ params, searchParams }: Props) {
  const { membership } = await requireContext();
  if (!can(membership, "sources:read")) return <ForbiddenState />;
  const { sourceId } = await params;
  if (!UUID.test(sourceId)) notFound();
  const sp = await searchParams;
  const tab: Tab = TABS.find((t) => t.id === sp.tab)?.id ?? "overview";
  const result = await call<Source>(`/v1/sources/${sourceId}`, { org: membership.org_id });
  if (!result.ok) return <ApiState result={result} returnTo={`/sources/${sourceId}`} />;
  const source = result.data;
  const st = sourceStatus(source.status);
  const base = `/sources/${source.id}`;

  return (
    <>
      <nav aria-label="Breadcrumb" className="mb-2 text-sm">
        <Link href="/sources" className="text-muted-foreground hover:underline">
          Data sources
        </Link>
      </nav>
      <PageHeader
        title={source.name}
        description={`${sourceChannel(source.channel).label} · added ${formatDateTime(source.created_at)}`}
        actions={<Badge tone={st.tone}>{st.label}</Badge>}
      />
      <LiveRefresh orgId={membership.org_id} events={["ingestion.batch.committed"]} realtimeUrl={process.env.NEXT_PUBLIC_REALTIME_URL} />
      <nav aria-label="Source sections" className="mb-6 flex gap-1 border-b border-border text-sm">
        {TABS.map((t) => (
          <Link
            key={t.id}
            href={t.id === "overview" ? base : `${base}?tab=${t.id}`}
            aria-current={tab === t.id ? "page" : undefined}
            className={cn(
              "-mb-px border-b-2 border-transparent px-3 py-2 text-muted-foreground hover:text-foreground",
              tab === t.id && "border-primary font-medium text-foreground",
            )}
          >
            {t.label}
          </Link>
        ))}
      </nav>
      {tab === "overview" ? <Overview source={source} /> : null}
      {tab === "tables" ? <Tables source={source} orgId={membership.org_id} canView={can(membership, "studio:read")} /> : null}
      {tab === "history" ? <History source={source} orgId={membership.org_id} cursor={sp.cursor} /> : null}
      {tab === "settings" ? <SourceSettings source={source} canWrite={can(membership, "sources:write")} update={updateSource} /> : null}
    </>
  );
}

function Fact({ label, children }: { label: string; children: React.ReactNode }) {
  return (
    <div>
      <dt className="text-xs text-muted-foreground">{label}</dt>
      <dd className="mt-0.5 font-medium">{children}</dd>
    </div>
  );
}

function Overview({ source }: { source: Source }) {
  const last = source.last_run;
  const lastStatus = last ? runStatus(last) : undefined;
  return (
    <div className="grid gap-4 md:grid-cols-2">
      <Card>
        <CardHeader>
          <CardTitle>At a glance</CardTitle>
        </CardHeader>
        <CardContent>
          <dl className="grid grid-cols-2 gap-4 text-sm">
            <Fact label="Files received">{formatNumber(source.files)}</Fact>
            <Fact label="Rows read">{formatNumber(source.rows)}</Fact>
            <Fact label="Runs">{formatNumber(source.runs)}</Fact>
            <Fact label="Problems in the last 7 days">{formatNumber(source.problems)}</Fact>
            <Fact label="Last successful run">{source.last_success_at ? relativeTime(source.last_success_at) : "Never"}</Fact>
            <Fact label="Freshness">When files arrive</Fact>
          </dl>
        </CardContent>
      </Card>
      <Card>
        <CardHeader>
          <CardTitle>How data arrives</CardTitle>
        </CardHeader>
        <CardContent className="flex flex-col gap-3 text-sm">
          <p>{sourceChannel(source.channel).how}</p>
          {source.status === "paused" ? <Notice tone="warning">This source is paused: it takes no new files.</Notice> : null}
          {["upload", "email", "sftp"].includes(source.channel) ? (
            <Link href="/sources/upload" className="w-fit text-primary hover:underline">
              {source.channel === "upload" ? "Upload files" : source.channel === "email" ? "See the e-mail-in address" : "Manage SFTP keys"}
            </Link>
          ) : null}
        </CardContent>
      </Card>
      <Card className="md:col-span-2">
        <CardHeader>
          <CardTitle>Latest run</CardTitle>
        </CardHeader>
        <CardContent className="text-sm">
          {last && lastStatus ? (
            <div className="flex flex-wrap items-center gap-3">
              <Badge tone={lastStatus.tone}>{lastStatus.label}</Badge>
              <span>{last.filename ?? "—"}</span>
              <span className="text-muted-foreground">{relativeTime(last.created_at)}</span>
              {last.reason ? <span className="text-muted-foreground">{reasonText(last.reason)?.title}</span> : null}
              <Link href={`/sources/${source.id}/runs/${last.id}`} className="ml-auto text-primary hover:underline">
                Details
              </Link>
            </div>
          ) : (
            <p className="text-muted-foreground">No runs yet.</p>
          )}
        </CardContent>
      </Card>
    </div>
  );
}

async function Tables({ source, orgId, canView }: { source: Source; orgId: string; canView: boolean }) {
  if (!canView) return <Notice>Your role cannot open datasets. Ask an owner or admin for Data Studio access.</Notice>;
  const qs = new URLSearchParams({ source_id: source.id, limit: "100" });
  const page = await call<DatasetList>(`/v1/datasets?${qs}`, { org: orgId, service: "data" });
  if (!page.ok) return <ApiState result={page} returnTo={`/sources/${source.id}?tab=tables`} />;
  const items = page.data.items;
  if (items.length === 0) {
    return <EmptyState title="No tables yet" description="Tables appear here once a file from this source has been read." />;
  }
  return (
    <>
      <Table aria-label="Tables from this source">
        <THead>
          <TR>
            <TH>Table</TH>
            <TH className="text-right">Rows</TH>
            <TH className="text-right">Columns</TH>
            <TH>Read as</TH>
            <TH>Added</TH>
          </TR>
        </THead>
        <TBody>
          {items.map((d) => (
            <TR key={d.id}>
              <TD>
                <Link href={`/studio/datasets/${d.id}`} className="font-medium text-primary hover:underline">
                  {d.name}
                </Link>
              </TD>
              <TD className="text-right tabular-nums">{formatNumber(d.row_count)}</TD>
              <TD className="text-right tabular-nums">{formatNumber(d.column_count)}</TD>
              <TD>{parserLabel(d.parser)}</TD>
              <TD>{relativeTime(d.created_at)}</TD>
            </TR>
          ))}
        </TBody>
      </Table>
      {page.data.next_cursor ? (
        <p className="mt-3 text-sm text-muted-foreground">
          Showing the newest 100 tables.{" "}
          <Link href="/studio/datasets" className="text-primary hover:underline">
            See all datasets
          </Link>
        </p>
      ) : null}
    </>
  );
}

async function History({ source, orgId, cursor }: { source: Source; orgId: string; cursor?: string }) {
  const qs = new URLSearchParams({ limit: "30" });
  if (cursor && UUID.test(cursor)) qs.set("cursor", cursor);
  const page = await call<SourceRunPage>(`/v1/sources/${source.id}/runs?${qs}`, { org: orgId });
  if (!page.ok) return <ApiState result={page} returnTo={`/sources/${source.id}?tab=history`} />;
  const runs = page.data.items;
  if (runs.length === 0) return <EmptyState title="No runs yet" description="Each file this source receives is one run." />;
  return (
    <>
      <Table aria-label="Sync history">
        <THead>
          <TR>
            <TH>When</TH>
            <TH>File</TH>
            <TH>How</TH>
            <TH>Status</TH>
            <TH className="text-right">Tables</TH>
            <TH className="text-right">Rows</TH>
            <TH>
              <span className="sr-only">Details</span>
            </TH>
          </TR>
        </THead>
        <TBody>
          {runs.map((r) => {
            const st = runStatus(r);
            return (
              <TR key={r.id}>
                <TD title={formatDateTime(r.created_at)}>{relativeTime(r.created_at)}</TD>
                <TD className="max-w-xs truncate">{r.filename ?? "—"}</TD>
                <TD className="text-muted-foreground">{triggerLabel(r)}</TD>
                <TD>
                  <Badge tone={st.tone}>{st.label}</Badge>
                  {r.reason ? <div className="text-xs text-muted-foreground">{reasonText(r.reason)?.title}</div> : null}
                </TD>
                <TD className="text-right tabular-nums">{r.datasets ?? "—"}</TD>
                <TD className="text-right tabular-nums">{r.rows !== null ? formatNumber(r.rows) : "—"}</TD>
                <TD className="text-right">
                  <Link href={`/sources/${source.id}/runs/${r.id}`} className="text-primary hover:underline">
                    {r.retryable ? "Details · can run again" : "Details"}
                  </Link>
                </TD>
              </TR>
            );
          })}
        </TBody>
      </Table>
      {page.data.next_cursor ? (
        <div className="mt-4 flex justify-end">
          <Button asChild variant="outline" size="sm">
            <Link href={`/sources/${source.id}?tab=history&cursor=${encodeURIComponent(page.data.next_cursor)}`}>Older runs</Link>
          </Button>
        </div>
      ) : null}
    </>
  );
}
