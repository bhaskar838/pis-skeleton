import type { CoreRecordPage, CoreRecordSummary } from "@dcs/api-client";
import { Badge, Button, EmptyState, ForbiddenState, Notice, PageHeader, Table, TBody, TD, TH, THead, TR } from "@dcs/ui";
import { X } from "lucide-react";
import type { Metadata } from "next";
import Link from "next/link";
import { notFound } from "next/navigation";

import { ApiState } from "@/components/api-state";
import { FilterBar } from "@/components/model/filter-bar";
import { call } from "@/lib/api";
import { requireContext } from "@/lib/context";
import {
  columnLabel,
  displayValue,
  ENTITY_NAME,
  filtersFrom,
  filterText,
  listColumns,
  modelHref,
  RECORD_ID,
  recordTitle,
} from "@/lib/model";
import { can } from "@/lib/org";
import { problemMessage } from "@/lib/problem";

export const metadata: Metadata = { title: "Business model" };

const PAGE = 50;

interface Search {
  filter?: string | string[];
  cursor?: string;
  deleted?: string;
}

// D-07: one entity's records (the current version of each), with filters that live in the address.
export default async function EntityPage({ params, searchParams }: { params: Promise<{ entity: string }>; searchParams: Promise<Search> }) {
  const { membership } = await requireContext();
  if (!can(membership, "studio:read")) return <ForbiddenState />;
  const { entity } = await params;
  if (!ENTITY_NAME.test(entity)) notFound();
  const search = await searchParams;
  const filters = filtersFrom(search.filter);
  const deleted = search.deleted === "1";
  const cursor = search.cursor && RECORD_ID.test(search.cursor) ? search.cursor : null;
  const qs = new URLSearchParams({ limit: String(PAGE) });
  for (const f of filters) qs.append("filter", f);
  if (deleted) qs.set("include_deleted", "true");
  if (cursor) qs.set("cursor", cursor);
  const org = membership.org_id;
  const page = await call<CoreRecordPage>(`/v1/core/${entity}?${qs}`, { org, service: "data" });
  // A filter the API refused: show why, with the filters so the person can take it off.
  const refused = !page.ok && page.status === 400 ? problemMessage(page.problem) : null;
  if (!page.ok && !refused) return <ApiState result={page} returnTo={`/studio/model/${entity}`} />;
  let info = page.ok ? page.data.entity : null;
  if (!info) {
    const plain = await call<CoreRecordPage>(`/v1/core/${entity}?limit=1`, { org, service: "data" });
    if (!plain.ok) return <ApiState result={plain} returnTo={`/studio/model/${entity}`} />;
    info = plain.data.entity;
  }
  const items = page.ok ? page.data.items : [];
  const shown = listColumns(info.columns, items.map((i) => i.values));

  return (
    <>
      <nav aria-label="Breadcrumb" className="mb-2 text-sm">
        <Link href="/studio/model" className="text-muted-foreground hover:underline">
          Business model
        </Link>
      </nav>
      <PageHeader title={info.label} description={info.description} />

      <section aria-label="Filters" className="mb-4 space-y-3">
        <FilterBar entity={entity} columns={info.columns} filters={filters} deleted={deleted} />
        <div className="flex flex-wrap items-center gap-2 text-sm">
          {filters.map((f, i) => (
            <Link
              key={`${f}-${i}`}
              href={modelHref(entity, filters.filter((_, j) => j !== i), { deleted })}
              className="inline-flex items-center gap-1 rounded-full bg-muted px-3 py-1 hover:bg-accent"
              aria-label={`Remove filter: ${filterText(f, info.columns)}`}
            >
              {filterText(f, info.columns)}
              <X className="size-3" aria-hidden />
            </Link>
          ))}
          <Link href={modelHref(entity, filters, { deleted: !deleted })} className="text-muted-foreground hover:underline">
            {deleted ? "Hide records deleted in the source" : "Include records deleted in the source"}
          </Link>
          {filters.length > 0 ? (
            <Link href={modelHref(entity, [], { deleted })} className="text-muted-foreground hover:underline">
              Clear filters
            </Link>
          ) : null}
        </div>
        {refused ? <Notice tone="warning">{refused}</Notice> : null}
      </section>

      {page.ok && items.length === 0 ? (
        <EmptyState
          title={filters.length ? "No records match" : "No records yet"}
          description={
            filters.length
              ? "Try fewer filters."
              : "Records appear here once a dataset with this kind of data has been mapped and loaded."
          }
        />
      ) : null}
      {items.length > 0 ? (
        <div className="overflow-x-auto">
          <Table aria-label={`${info.label} records`}>
            <THead>
              <TR>
                <TH>Record</TH>
                {shown.map((c) => (
                  <TH key={c.name} title={c.description}>
                    {columnLabel(c)}
                  </TH>
                ))}
              </TR>
            </THead>
            <TBody>
              {items.map((r: CoreRecordSummary) => (
                <TR key={r.id}>
                  <TD className="max-w-xs truncate font-medium">
                    <Link href={`/studio/model/${entity}/${r.id}`} className="hover:underline">
                      {recordTitle(r.id, r.values, info.columns)}
                    </Link>
                    {r.is_deleted ? (
                      <Badge tone="warning" className="ml-2">
                        Deleted in source
                      </Badge>
                    ) : null}
                  </TD>
                  {shown.map((c) => {
                    const v = displayValue(c, r.values);
                    return (
                      <TD key={c.name} className={`max-w-xs truncate ${v.muted ? "text-muted-foreground" : ""}`}>
                        {v.href ? (
                          <Link href={v.href} className="font-mono text-xs hover:underline">
                            {v.text}
                          </Link>
                        ) : (
                          v.text
                        )}
                      </TD>
                    );
                  })}
                </TR>
              ))}
            </TBody>
          </Table>
        </div>
      ) : null}
      {page.ok && (cursor || page.data.next_cursor) ? (
        <div className="mt-4 flex justify-end gap-2">
          {cursor ? (
            <Button asChild variant="outline" size="sm">
              <Link href={modelHref(entity, filters, { deleted })}>First page</Link>
            </Button>
          ) : null}
          {page.data.next_cursor ? (
            <Button asChild variant="outline" size="sm">
              <Link href={modelHref(entity, filters, { deleted, cursor: page.data.next_cursor })}>Next page</Link>
            </Button>
          ) : null}
        </div>
      ) : null}
    </>
  );
}
