import type { Schemas } from "@dcs/api-client";
import { Card, CardContent, CardHeader, CardTitle, Notice, PageHeader } from "@dcs/ui";
import type { Metadata } from "next";
import Link from "next/link";
import { notFound } from "next/navigation";

import { ApiState } from "@/components/api-state";
import { VersionActions } from "@/components/tool-forms";
import { ContractReportView, ImageFacts, ManifestView, ReportBadge, Status, when } from "@/components/tools";
import { call } from "@/lib/api";
import { nextStep, reportOf, STATUS_HINT, TOOL_ID, toolHref, VERSION, versionActions } from "@/lib/tools";

export const metadata: Metadata = { title: "Tool version" };

// M-09: one version: its contract-test report (ADR-0111), image and manifest; publish, test again or retire it
// (ADR-0112, ADR-0110 §4) for staff who may change the registry.
export default async function ToolVersionPage({ params }: { params: Promise<{ toolId: string; version: string }> }) {
  const raw = await params;
  const toolId = decodeURIComponent(raw.toolId);
  const version = decodeURIComponent(raw.version);
  if (!TOOL_ID.test(toolId) || !VERSION.test(version)) notFound();
  const [found, tool, me] = await Promise.all([
    call<Schemas["VersionOut"]>(`/v1/admin/registry/tools/${toolId}/versions/${version}`),
    call<Schemas["ToolDetail"]>(`/v1/admin/registry/tools/${toolId}`),
    call<Schemas["StaffMeOut"]>("/v1/admin/me"),
  ]);
  if (!found.ok) return <ApiState result={found} />;
  const v = found.data;
  const name = tool.ok ? tool.data.name : toolId;
  const canWrite = me.ok && me.data.permissions.includes("platform:tools:write");
  const actions = versionActions(v, tool.ok ? tool.data.status : "active", canWrite);
  const step = nextStep(v);
  return (
    <>
      <nav aria-label="Breadcrumb" className="mb-2 flex gap-2 text-sm text-muted-foreground">
        <Link href="/tools" className="hover:underline">
          Tool registry
        </Link>
        <span aria-hidden>/</span>
        <Link href={toolHref(toolId)} className="hover:underline">
          {name}
        </Link>
      </nav>
      <PageHeader title={`${name} ${v.version}`} description={`${v.tool_id} · imported by ${v.imported_by} on ${when(v.imported_at)}`} />
      <div className="mb-4 flex flex-wrap items-center gap-3 text-sm">
        <Status status={v.status} />
        <span className="text-muted-foreground">Contract test:</span>
        <ReportBadge contractTest={v.contract_test} />
        {v.published_at ? <span className="text-muted-foreground">Published {when(v.published_at)}</span> : null}
        {v.retired_at ? <span className="text-muted-foreground">Retired {when(v.retired_at)}</span> : null}
      </div>
      <div className="mb-4">
        <Notice tone={v.status === "rejected" ? "danger" : v.status === "imported" ? "warning" : "info"}>
          {STATUS_HINT[v.status] ?? v.status} {step}
        </Notice>
      </div>
      <div className="grid gap-4 lg:grid-cols-[1fr_22rem]">
        <Card>
          <CardHeader>
            <CardTitle>Contract test</CardTitle>
          </CardHeader>
          <CardContent>
            <ContractReportView report={reportOf(v.contract_test)} />
          </CardContent>
        </Card>
        {actions.length ? (
          <Card>
            <CardHeader>
              <CardTitle>Roll out</CardTitle>
            </CardHeader>
            <CardContent>
              <VersionActions toolId={v.tool_id} version={v.version} actions={actions} />
            </CardContent>
          </Card>
        ) : null}
      </div>
      <div className="mt-4 grid gap-4 lg:grid-cols-2">
        <Card>
          <CardHeader>
            <CardTitle>Image</CardTitle>
          </CardHeader>
          <CardContent>
            <ImageFacts image={v.image} digest={v.image_digest} repository={v.repository} />
          </CardContent>
        </Card>
        <Card>
          <CardHeader>
            <CardTitle>Manifest</CardTitle>
          </CardHeader>
          <CardContent>
            <ManifestView manifest={v.manifest} />
          </CardContent>
        </Card>
      </div>
    </>
  );
}
