import type { DatasetList, DatasetSummary } from "@dcs/api-client";
import { Badge, Button, EmptyState, ForbiddenState, formatNumber, PageHeader, relativeTime, Table, TBody, TD, TH, THead, TR } from "@dcs/ui";
import type { Metadata } from "next";
import Link from "next/link";

import { ApiState } from "@/components/api-state";
import { LiveRefresh } from "@/components/shell/live";
import { call } from "@/lib/api";
import { requireContext } from "@/lib/context";
import { datasetStatus, parserLabel } from "@/lib/ingest";
import { can } from "@/lib/org";

export const metadata: Metadata = { title: "Datasets" };

const CURSOR = /^[A-Za-z0-9_-]{1,200}$/;

// D-01: dataset inventory (raw registry, P1-T11b).
export default async function DatasetsPage({ searchParams }: { searchParams: Promise<{ cursor?: string }> }) {
  const { membership } = await requireContext();
  if (!can(membership, "studio:read")) return <ForbiddenState />;
  const { cursor } = await searchParams;
  const qs = new URLSearchParams({ limit: "50" });
  if (cursor && CURSOR.test(cursor)) qs.set("cursor", cursor);
  const page = await call<DatasetList>(`/v1/datasets?${qs}`, { org: membership.org_id, service: "data" });
  if (!page.ok) return <ApiState result={page} returnTo="/studio/datasets" />;
  const items = page.data.items;
  return (
    <>
      <PageHeader title="Datasets" description="Every table found in your files, exactly as received." />
      <LiveRefresh
        orgId={membership.org_id}
        events={["ingestion.batch.committed", "dataset.profiled"]}
        realtimeUrl={process.env.NEXT_PUBLIC_REALTIME_URL}
      />
      {items.length === 0 ? (
        <EmptyState
          title="No datasets yet"
          description="Upload a spreadsheet or CSV file. Each table we find in it becomes a dataset here."
          action={
            can(membership, "sources:read") ? (
              <Button asChild size="sm">
                <Link href="/sources/upload">Upload files</Link>
              </Button>
            ) : undefined
          }
        />
      ) : (
        <Table aria-label="Datasets">
          <THead>
            <TR>
              <TH>Name</TH>
              <TH className="text-right">Rows</TH>
              <TH className="text-right">Columns</TH>
              <TH>Read as</TH>
              <TH>Profile</TH>
              <TH>Added</TH>
            </TR>
          </THead>
          <TBody>
            {items.map((d: DatasetSummary) => {
              const status = datasetStatus(d.status);
              return (
                <TR key={d.id}>
                  <TD className="max-w-sm truncate font-medium">
                    <Link href={`/studio/datasets/${d.id}`} className="hover:underline" title={d.name}>
                      {d.name}
                    </Link>
                  </TD>
                  <TD className="text-right tabular-nums">{formatNumber(d.row_count)}</TD>
                  <TD className="text-right tabular-nums">{formatNumber(d.column_count)}</TD>
                  <TD>{parserLabel(d.parser)}</TD>
                  <TD>
                    <Badge tone={status.tone}>{status.label}</Badge>
                  </TD>
                  <TD className="whitespace-nowrap text-muted-foreground">{relativeTime(d.created_at)}</TD>
                </TR>
              );
            })}
          </TBody>
        </Table>
      )}
      {page.data.next_cursor ? (
        <div className="mt-4 flex justify-end">
          <Button asChild variant="outline" size="sm">
            <Link href={`/studio/datasets?cursor=${encodeURIComponent(page.data.next_cursor)}`}>Older</Link>
          </Button>
        </div>
      ) : null}
    </>
  );
}
