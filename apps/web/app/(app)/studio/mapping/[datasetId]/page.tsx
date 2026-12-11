import type { ConciergeCase, MappingWorkbench, TpsList } from "@dcs/api-client";
import { ForbiddenState, PageHeader } from "@dcs/ui";
import type { Metadata } from "next";
import Link from "next/link";
import { notFound } from "next/navigation";

import { ApiState } from "@/components/api-state";
import { AskTeam } from "@/components/mapping/ask-team";
import { Workbench } from "@/components/mapping/workbench";
import { call } from "@/lib/api";
import { requireContext } from "@/lib/context";
import { can } from "@/lib/org";

import { askTeam, decide, dryRun, replay, saveEdit, validateExpr } from "../actions";

export const metadata: Metadata = { title: "Mapping Workbench" };

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

// D-03: one dataset's mapping (ADR-0071 to ADR-0074). Reads come from data-api; every change goes through control-api.
export default async function WorkbenchPage({
  params,
  searchParams,
}: {
  params: Promise<{ datasetId: string }>;
  searchParams: Promise<{ version?: string }>;
}) {
  const { membership } = await requireContext();
  if (!can(membership, "mapping:read")) return <ForbiddenState />;
  const { datasetId } = await params;
  if (!UUID.test(datasetId)) notFound();
  const { version } = await searchParams;
  const chosen = version && /^[1-9][0-9]{0,8}$/.test(version) ? `?version=${version}` : "";
  const org = membership.org_id;
  const returnTo = `/studio/mapping/${datasetId}`;
  const bench = await call<MappingWorkbench>(`/v1/mappings/${datasetId}${chosen}`, { org, service: "data" });
  if (!bench.ok) return <ApiState result={bench} returnTo={returnTo} />;
  const [pipeline, help] = await Promise.all([
    can(membership, "pipeline:read") ? call<TpsList>("/v1/tps?limit=20", { org, service: "data" }) : null,
    call<ConciergeCase>(`/v1/mappings/${datasetId}/help`, { org }), // 404: nobody has asked
  ]);
  const { dataset, versions, live, selected } = bench.data;

  return (
    <>
      <nav aria-label="Breadcrumb" className="mb-2 text-sm">
        <Link href="/studio/mapping" className="text-muted-foreground hover:underline">
          Mapping
        </Link>
      </nav>
      <PageHeader
        title={dataset.name}
        description={`${dataset.row_count.toLocaleString()} rows, ${dataset.columns.length} columns.`}
      />
      <Workbench
        key={selected?.id ?? "none"}
        dataset={dataset}
        versions={versions}
        live={live ?? null}
        selected={selected ?? null}
        tps={pipeline?.ok ? pipeline.data.items : null}
        can={{
          write: can(membership, "mapping:write"),
          approve: can(membership, "mapping:approve"),
          replay: can(membership, "pipeline:replay"),
        }}
        actions={{ validateExpr, saveEdit, dryRun, decide, replay }}
      />
      <div className="mt-6 max-w-xl">
        <AskTeam datasetId={dataset.id} latest={help.ok ? help.data : null} canAsk={can(membership, "mapping:write")} askTeam={askTeam} />
      </div>
    </>
  );
}
