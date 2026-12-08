import type { CoreEntity, CoreEntityList } from "@dcs/api-client";
import { Badge, Button, EmptyState, ForbiddenState, formatNumber, PageHeader, Table, TBody, TD, TH, THead, TR } from "@dcs/ui";
import type { Metadata } from "next";
import Link from "next/link";

import { ApiState } from "@/components/api-state";
import { LiveRefresh } from "@/components/shell/live";
import { call } from "@/lib/api";
import { requireContext } from "@/lib/context";
import { humanize } from "@/lib/model";
import { can } from "@/lib/org";

export const metadata: Metadata = { title: "Business model" };

// D-07: the business model explorer (P2-T13a): the CBM entities and how many records each holds.
export default async function ModelPage() {
  const { membership } = await requireContext();
  if (!can(membership, "studio:read")) return <ForbiddenState />;
  const index = await call<CoreEntityList>("/v1/core", { org: membership.org_id, service: "data" });
  if (!index.ok) return <ApiState result={index} returnTo="/studio/model" />;
  const items = index.data.items;
  const total = items.reduce((sum, e) => sum + e.rows, 0);
  return (
    <>
      <PageHeader
        title="Business model"
        description="Your data in one shape: customers, people, memberships and more, whichever file or system they came from."
      />
      <LiveRefresh orgId={membership.org_id} events={["core.dataset_loaded"]} realtimeUrl={process.env.NEXT_PUBLIC_REALTIME_URL} />
      {total === 0 ? (
        <div className="mb-6">
          <EmptyState
            title="No records yet"
            description="Records appear here once a dataset has been mapped to the business model and loaded."
            action={
              <Button asChild size="sm" variant="outline">
                <Link href="/studio/datasets">See datasets</Link>
              </Button>
            }
          />
        </div>
      ) : null}
      <Table aria-label="Entities">
        <THead>
          <TR>
            <TH>Entity</TH>
            <TH>Area</TH>
            <TH className="text-right">Records</TH>
            <TH>What it holds</TH>
          </TR>
        </THead>
        <TBody>
          {items.map((e: CoreEntity) => (
            <TR key={e.name}>
              <TD className="whitespace-nowrap font-medium">
                <Link href={`/studio/model/${e.name}`} className="hover:underline">
                  {e.label}
                </Link>
              </TD>
              <TD>
                <Badge tone="neutral">{humanize(e.domain)}</Badge>
              </TD>
              <TD className={`text-right tabular-nums ${e.rows === 0 ? "text-muted-foreground" : ""}`}>{formatNumber(e.rows)}</TD>
              <TD className="max-w-xl text-muted-foreground">{e.description}</TD>
            </TR>
          ))}
        </TBody>
      </Table>
    </>
  );
}
