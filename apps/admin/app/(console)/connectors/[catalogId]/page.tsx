import type { Schemas } from "@dcs/api-client";
import { Card, CardContent, CardDescription, CardHeader, CardTitle, PageHeader } from "@dcs/ui";
import type { Metadata } from "next";
import Link from "next/link";
import { notFound } from "next/navigation";

import { ApiState } from "@/components/api-state";
import { Evidence, HealthView, Versions } from "@/components/registry";
import { OperatorForm } from "@/components/registry-forms";
import { call } from "@/lib/api";
import { CATALOG_ID } from "@/lib/registry";

export const metadata: Metadata = { title: "Connector" };

// M-04: one catalog entry, its evidence, its connector's versions and week, and the operator's values (ADR-0132).
export default async function ConnectorPage({ params }: { params: Promise<{ catalogId: string }> }) {
  const catalogId = decodeURIComponent((await params).catalogId);
  if (!CATALOG_ID.test(catalogId)) notFound();
  const [found, me] = await Promise.all([
    call<Schemas["CatalogAdminEntryOut"]>(`/v1/admin/connectors/${catalogId}`),
    call<Schemas["StaffMeOut"]>("/v1/admin/me"),
  ]);
  if (!found.ok) return <ApiState result={found} />;
  const e = found.data;
  const canWrite = me.ok && me.data.permissions.includes("platform:connectors:write");
  return (
    <>
      <nav aria-label="Breadcrumb" className="mb-2 text-sm">
        <Link href="/connectors" className="text-muted-foreground hover:underline">
          Connector registry
        </Link>
      </nav>
      <PageHeader title={e.display_name} description={e.id} />
      <div className="grid gap-4 lg:grid-cols-[1fr_24rem]">
        <div className="flex flex-col gap-4">
          <Card>
            <CardHeader>
              <CardTitle>Research data</CardTitle>
              <CardDescription>From the release&apos;s seed. A change is a pull request with its evidence.</CardDescription>
            </CardHeader>
            <CardContent>
              <Evidence entry={e} />
            </CardContent>
          </Card>
          <Card>
            <CardHeader>
              <CardTitle>Connector versions</CardTitle>
            </CardHeader>
            <CardContent>
              <Versions entry={e} />
            </CardContent>
          </Card>
          <Card>
            <CardHeader>
              <CardTitle>The last 7 days</CardTitle>
            </CardHeader>
            <CardContent>
              <HealthView health={e.health ?? null} />
            </CardContent>
          </Card>
        </div>
        <Card>
          <CardHeader>
            <CardTitle>Operator</CardTitle>
            <CardDescription>
              {canWrite ? "Every change is audited. A deploy's reload never overwrites these." : "Staff with the registry's write permission change these."}
            </CardDescription>
          </CardHeader>
          <CardContent>
            {canWrite ? (
              <OperatorForm entry={e} />
            ) : (
              <dl className="grid grid-cols-[8rem_1fr] gap-2 text-sm">
                <dt className="text-muted-foreground">Offered</dt>
                <dd>{e.enabled ? "Enabled" : "Disabled"}</dd>
                <dt className="text-muted-foreground">Aliases</dt>
                <dd>{e.operator_aliases.join(", ") || "None"}</dd>
                <dt className="text-muted-foreground">Notes</dt>
                <dd className="whitespace-pre-wrap">{e.operator_notes ?? "None"}</dd>
                <dt className="text-muted-foreground">Rate</dt>
                <dd>{e.rate_per_second !== null ? `${e.rate_per_second} a second` : "The connector's own"}</dd>
              </dl>
            )}
          </CardContent>
        </Card>
      </div>
    </>
  );
}
