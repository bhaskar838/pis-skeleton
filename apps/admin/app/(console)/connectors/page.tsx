import type { Schemas } from "@dcs/api-client";
import { Button, Input, PageHeader } from "@dcs/ui";
import type { Metadata } from "next";
import Link from "next/link";

import { ApiState } from "@/components/api-state";
import { RegistryTable } from "@/components/registry";
import { call } from "@/lib/api";
import { filtered, filterFrom } from "@/lib/registry";

export const metadata: Metadata = { title: "Connectors" };

const VIEWS = [
  ["all", "Every entry"],
  ["shipped", "With a connector"],
  ["disabled", "Disabled"],
  ["hypotheses", "Hypotheses"],
  ["dropped", "Not in this release"],
] as const;

// M-04 (Wheels): the connector catalog as staff run it (ADR-0132). The seeds' research data comes from the release;
// staff change only the operator's values, on an entry's page.
export default async function ConnectorsPage({ searchParams }: { searchParams: Promise<Record<string, string | string[] | undefined>> }) {
  const filter = filterFrom(await searchParams);
  const list = await call<Schemas["CatalogAdminListOut"]>("/v1/admin/connectors");
  if (!list.ok) return <ApiState result={list} />;
  const entries = filtered(list.data.items, filter);
  const shipped = list.data.items.filter((e) => e.versions.some((v) => v.status === "active")).length;
  return (
    <>
      <PageHeader
        title="Connector registry"
        description={`${list.data.items.length} systems in the catalog, ${shipped} with a connector this deployment ships. Research data comes from the release's seeds, with its evidence; staff set only whether an entry is offered, its aliases, notes and a lower rate.`}
      />
      <div className="mb-4 flex flex-wrap items-end justify-between gap-3">
        <form method="get" className="flex flex-wrap items-end gap-2" role="search" aria-label="Filter the registry">
          <label className="flex flex-col gap-1 text-sm">
            <span className="text-muted-foreground">Name, alias or category</span>
            <Input name="q" defaultValue={filter.q} maxLength={80} className="w-64" />
          </label>
          <label className="flex flex-col gap-1 text-sm">
            <span className="text-muted-foreground">Show</span>
            <select name="view" defaultValue={filter.view} className="h-9 rounded-md border border-border bg-background px-2 text-sm">
              {VIEWS.map(([value, label]) => (
                <option key={value} value={value}>
                  {label}
                </option>
              ))}
            </select>
          </label>
          <Button type="submit" variant="outline">
            Filter
          </Button>
        </form>
        <Link href="/connectors/candidates" className="text-sm text-primary hover:underline">
          Names the catalog did not know
        </Link>
      </div>
      <RegistryTable entries={entries} />
    </>
  );
}
