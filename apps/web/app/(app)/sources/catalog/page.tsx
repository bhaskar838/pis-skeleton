import type { CatalogEntrySummary } from "@dcs/api-client";
import { ForbiddenState, PageHeader } from "@dcs/ui";
import type { Metadata } from "next";
import Link from "next/link";

import { ApiState } from "@/components/api-state";
import { CatalogView } from "@/components/sources/catalog-view";
import { call } from "@/lib/api";
import { catalogQuery, readFilter } from "@/lib/catalog";
import { requireContext } from "@/lib/context";
import { can } from "@/lib/org";

import { requestConnector } from "./actions";

export const metadata: Metadata = { title: "Find your system" };

// S-02 (P4-T9c, ADR-0144): the connector catalog, searched by the address's `q` and `category` (a GET form), each
// system with what DCS can do with it; "Request a connector" for a system it does not list.
export default async function CatalogPage({
  searchParams,
}: {
  searchParams: Promise<Record<string, string | string[] | undefined>>;
}) {
  const { membership } = await requireContext();
  if (!can(membership, "sources:write")) return <ForbiddenState />;
  const filter = readFilter(await searchParams);
  const result = await call<CatalogEntrySummary[]>(catalogQuery(filter), { org: membership.org_id });
  if (!result.ok) return <ApiState result={result} returnTo="/sources/catalog" />;
  return (
    <>
      <nav aria-label="Breadcrumb" className="mb-2 text-sm">
        <Link href="/sources" className="text-muted-foreground hover:underline">
          Data sources
        </Link>
      </nav>
      <PageHeader
        title="Find your system"
        description="Search the systems DCS knows, see how it reads each one, and connect it or upload its exports."
      />
      <CatalogView filter={filter} entries={result.data} request={requestConnector} />
    </>
  );
}
