import type { MappingVersionList } from "@dcs/api-client";
import { Badge, EmptyState, ForbiddenState, PageHeader, Table, TBody, TD, TH, THead, TR } from "@dcs/ui";
import type { Metadata } from "next";
import Link from "next/link";

import { ApiState } from "@/components/api-state";
import { call } from "@/lib/api";
import { requireContext } from "@/lib/context";
import {
  actorLabel,
  confidenceText,
  confidenceTone,
  latestPerDataset,
  STATUS_LABEL,
  STATUS_TONE,
  type VersionStatus,
  workbenchHref,
} from "@/lib/mapping";
import { can } from "@/lib/org";

export const metadata: Metadata = { title: "Mapping" };

// D-03 entry: each mapped dataset with its newest version; a draft waiting for a decision shows first.
export default async function MappingPage() {
  const { membership } = await requireContext();
  if (!can(membership, "mapping:read")) return <ForbiddenState />;
  const page = await call<MappingVersionList>("/v1/mappings?limit=200", { org: membership.org_id, service: "data" });
  if (!page.ok) return <ApiState result={page} returnTo="/studio/mapping" />;
  const latest = latestPerDataset(page.data.items);

  return (
    <>
      <PageHeader
        title="Mapping"
        description="How each dataset's columns become the business model. Open a dataset to check its mapping, change it, dry-run it and decide."
      />
      {latest.length === 0 ? (
        <EmptyState title="No mappings yet" description="A dataset is mapped after it has been uploaded and profiled." />
      ) : (
        <div className="overflow-x-auto">
          <Table aria-label="Mapped datasets">
            <THead>
              <TR>
                <TH>Dataset</TH>
                <TH>Each row is</TH>
                <TH>Newest version</TH>
                <TH>Confidence</TH>
                <TH>Dry run</TH>
                <TH>Proposed by</TH>
              </TR>
            </THead>
            <TBody>
              {latest.map((v) => (
                <TR key={v.dataset_id}>
                  <TD>
                    <Link href={workbenchHref(v.dataset_id)} className="font-medium hover:underline">
                      {v.dataset_name ?? v.dataset_id}
                    </Link>
                  </TD>
                  <TD>{v.target_entity}</TD>
                  <TD>
                    <span className="flex items-center gap-2">
                      v{v.version}
                      <Badge tone={STATUS_TONE[v.status as VersionStatus]}>{STATUS_LABEL[v.status as VersionStatus]}</Badge>
                    </span>
                  </TD>
                  <TD>
                    <Badge tone={confidenceTone(v.confidence ?? null)}>{confidenceText(v.confidence ?? null)}</Badge>
                  </TD>
                  <TD>
                    {v.dry_run_passed === null || v.dry_run_passed === undefined ? (
                      <span className="text-muted-foreground">Not yet</span>
                    ) : v.dry_run_passed ? (
                      <Badge tone="success">Passed</Badge>
                    ) : (
                      <Badge tone="danger">Did not pass</Badge>
                    )}
                  </TD>
                  <TD>{actorLabel(v.proposed_by)}</TD>
                </TR>
              ))}
            </TBody>
          </Table>
        </div>
      )}
    </>
  );
}
