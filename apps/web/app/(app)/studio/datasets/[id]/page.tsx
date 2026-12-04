import type { DatasetDetail, DatasetProfile, DatasetRowPage } from "@dcs/api-client";
import { ForbiddenState, formatNumber, Notice, PageHeader, relativeTime } from "@dcs/ui";
import type { Metadata } from "next";
import Link from "next/link";
import { notFound } from "next/navigation";

import { ApiState } from "@/components/api-state";
import { DatasetExplorer } from "@/components/datasets/explorer";
import { ProfilePanel } from "@/components/datasets/profile-panel";
import { LiveRefresh } from "@/components/shell/live";
import { call } from "@/lib/api";
import { requireContext } from "@/lib/context";
import { parserLabel, tableLocation } from "@/lib/ingest";
import { can } from "@/lib/org";
import { problemMessage } from "@/lib/problem";

export const metadata: Metadata = { title: "Dataset" };

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
const FIRST_PAGE = 500;

// D-02: dataset explorer (rows as received, where each came from) and its basic profile.
export default async function DatasetPage({ params }: { params: Promise<{ id: string }> }) {
  const { membership } = await requireContext();
  if (!can(membership, "studio:read")) return <ForbiddenState />;
  const { id } = await params;
  if (!UUID.test(id)) notFound();
  const org = membership.org_id;
  const [detail, profile, rows] = await Promise.all([
    call<DatasetDetail>(`/v1/datasets/${id}`, { org, service: "data" }),
    call<DatasetProfile>(`/v1/datasets/${id}/profile`, { org, service: "data" }),
    call<DatasetRowPage>(`/v1/datasets/${id}/rows?cursor=0&limit=${FIRST_PAGE}`, { org, service: "data" }),
  ]);
  if (!detail.ok) return <ApiState result={detail} returnTo={`/studio/datasets/${id}`} />;
  const d = detail.data;
  const profiled = profile.ok && profile.data.status === "profiled";
  const types = profile.ok && profiled ? Object.fromEntries(profile.data.columns.map((c) => [c.name, c.inferred_type])) : {};
  const originals = new Map(d.columns.map((c) => [c.name, c.original]));
  const facts = [
    `${formatNumber(d.row_count)} rows`,
    `${formatNumber(d.column_count)} columns`,
    parserLabel(d.parser),
    tableLocation(d.source_locator),
    `added ${relativeTime(d.created_at)}`,
  ].filter(Boolean);

  return (
    <>
      <nav aria-label="Breadcrumb" className="mb-2 text-sm">
        <Link href="/studio/datasets" className="text-muted-foreground hover:underline">
          Datasets
        </Link>
      </nav>
      <PageHeader title={d.name} description={facts.join(" · ")} />
      {!profiled ? (
        <LiveRefresh orgId={org} events={["dataset.profiled"]} datasetId={d.id} realtimeUrl={process.env.NEXT_PUBLIC_REALTIME_URL} />
      ) : null}
      {d.warnings.length > 0 ? (
        <Notice tone="warning">
          <p className="font-medium">Notes from reading the file</p>
          <ul className="mt-1 list-disc pl-5">
            {d.warnings.map((w, i) => (
              <li key={`${w}-${i}`}>{w}</li>
            ))}
          </ul>
        </Notice>
      ) : null}

      <section className="mt-6" aria-labelledby="rows-heading">
        <h2 id="rows-heading" className="mb-3 text-lg font-semibold">
          Rows as received
        </h2>
        {rows.ok ? (
          <DatasetExplorer
            datasetId={d.id}
            columns={rows.data.columns.map((name) => ({ name, original: originals.get(name) ?? null }))}
            types={types}
            total={rows.data.total}
            initial={rows.data}
          />
        ) : (
          <Notice tone="warning">
            {rows.status >= 500 ? "The rows can't be read right now. Try again shortly." : problemMessage(rows.problem)}
          </Notice>
        )}
      </section>

      <section className="mt-8" aria-labelledby="profile-heading">
        <h2 id="profile-heading" className="mb-3 text-lg font-semibold">
          Profile
        </h2>
        {profile.ok ? <ProfilePanel profile={profile.data} /> : <Notice tone="warning">The profile could not be loaded.</Notice>}
      </section>
    </>
  );
}
