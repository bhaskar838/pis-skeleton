import type { Schemas } from "@dcs/api-client";
import { Button, PageHeader } from "@dcs/ui";
import type { Metadata } from "next";
import Link from "next/link";

import { ApiState } from "@/components/api-state";
import { CandidateTable } from "@/components/registry";
import { call } from "@/lib/api";
import { CANDIDATE_STATUSES, type CandidateStatus } from "@/lib/registry";

export const metadata: Metadata = { title: "Catalog candidates" };

// M-04: the names organisations typed that the catalog did not know, once per name, for triage (ADR-0132).
export default async function CandidatesPage({ searchParams }: { searchParams: Promise<{ status?: string }> }) {
  const asked = (await searchParams).status;
  const status: CandidateStatus = CANDIDATE_STATUSES.includes(asked as CandidateStatus) ? (asked as CandidateStatus) : "new";
  const [list, me] = await Promise.all([
    call<Schemas["CatalogCandidateListOut"]>(`/v1/admin/catalog/candidates?status=${status}`),
    call<Schemas["StaffMeOut"]>("/v1/admin/me"),
  ]);
  if (!list.ok) return <ApiState result={list} />;
  const canWrite = me.ok && me.data.permissions.includes("platform:connectors:write");
  return (
    <>
      <nav aria-label="Breadcrumb" className="mb-2 text-sm">
        <Link href="/connectors" className="text-muted-foreground hover:underline">
          Connector registry
        </Link>
      </nav>
      <PageHeader
        title="Names the catalog did not know"
        description="What owners typed in onboarding that no entry matched, with how many organisations typed it. Merging makes the name an entry's alias, so the next owner who types it gets the entry; a name to research waits for a seed."
      />
      <form method="get" className="mb-4 flex items-end gap-2" aria-label="Filter the candidates">
        <label className="flex flex-col gap-1 text-sm">
          <span className="text-muted-foreground">Status</span>
          <select name="status" defaultValue={status} className="h-9 rounded-md border border-border bg-background px-2 text-sm">
            {CANDIDATE_STATUSES.map((s) => (
              <option key={s} value={s}>
                {s}
              </option>
            ))}
          </select>
        </label>
        <Button type="submit" variant="outline">
          Show
        </Button>
      </form>
      <CandidateTable candidates={list.data.items} canWrite={canWrite} />
    </>
  );
}
