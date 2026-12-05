import type { DocumentList, DocumentSearchResult, DocumentSummary } from "@dcs/api-client";
import { Badge, Button, EmptyState, ForbiddenState, formatNumber, Input, PageHeader, relativeTime, Table, TBody, TD, TH, THead, TR } from "@dcs/ui";
import type { Metadata } from "next";
import Link from "next/link";

import { ApiState } from "@/components/api-state";
import { Snippet } from "@/components/documents/snippet";
import { LiveRefresh } from "@/components/shell/live";
import { call } from "@/lib/api";
import { requireContext } from "@/lib/context";
import { documentName, documentOrigin, hitHref, pageCount, placeLabel } from "@/lib/documents";
import { can } from "@/lib/org";

export const metadata: Metadata = { title: "Documents" };

const CURSOR = /^[A-Za-z0-9_-]{1,200}$/;
const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
const OFFSET = /^\d{1,4}$/;
const PAGE_SIZE = 20;

type Search = { q?: string; document_id?: string; offset?: string; cursor?: string };

// D-03: documents store (P1-T7e): every document's text, searchable; tables stay datasets.
export default async function DocumentsPage({ searchParams }: { searchParams: Promise<Search> }) {
  const { membership } = await requireContext();
  if (!can(membership, "studio:read")) return <ForbiddenState />;
  const sp = await searchParams;
  const q = (sp.q ?? "").trim().slice(0, 500);
  const within = sp.document_id && UUID.test(sp.document_id) ? sp.document_id : undefined;

  return (
    <>
      <PageHeader
        title="Documents"
        description="The text of your PDFs, Word files, slides, web pages and scanned or photographed images, ready to search. Their tables are datasets."
      />
      <LiveRefresh orgId={membership.org_id} events={["documents.indexed"]} realtimeUrl={process.env.NEXT_PUBLIC_REALTIME_URL} />
      <form className="mb-6 flex flex-wrap items-end gap-2" method="get" role="search">
        <Input name="q" defaultValue={q} placeholder="Words to find, e.g. invoice “late fee” -draft" className="w-96 max-w-full" aria-label="Search documents" maxLength={500} />
        {within ? <input type="hidden" name="document_id" value={within} /> : null}
        <Button type="submit">Search</Button>
        {q ? (
          <Button asChild variant="ghost">
            <Link href="/studio/documents">Clear</Link>
          </Button>
        ) : null}
      </form>
      {q ? <Results q={q} within={within} offset={sp.offset} org={membership.org_id} /> : <Inventory cursor={sp.cursor} org={membership.org_id} canUpload={can(membership, "sources:read")} />}
    </>
  );
}

async function Results({ q, within, offset, org }: { q: string; within?: string; offset?: string; org: string }) {
  const qs = new URLSearchParams({ q, limit: String(PAGE_SIZE) });
  if (within) qs.set("document_id", within);
  if (offset && OFFSET.test(offset)) qs.set("offset", offset);
  const result = await call<DocumentSearchResult>(`/v1/documents/search?${qs}`, { org, service: "data" });
  if (!result.ok) return <ApiState result={result} returnTo="/studio/documents" />;
  const hits = result.data.hits;
  if (hits.length === 0) {
    return <EmptyState title="Nothing found" description="Try fewer or other words. Words are matched whole, in any language." />;
  }
  const more = new URLSearchParams(qs);
  more.delete("limit");
  if (result.data.next_offset !== null) more.set("offset", String(result.data.next_offset));
  return (
    <>
      <ol className="space-y-3" aria-label="Search results">
        {hits.map((hit) => {
          const where = [documentOrigin(hit), placeLabel(hit.unit, hit.page)].filter(Boolean).join(" · ");
          return (
            <li key={`${hit.document_id}-${hit.ordinal}`} className="rounded-md border border-border p-3">
              <Link href={hitHref(hit)} className="font-medium hover:underline">
                {documentName(hit)}
              </Link>
              {where ? <p className="text-xs text-muted-foreground">{where}</p> : null}
              <div className="mt-1">
                <Snippet text={hit.snippet} />
              </div>
            </li>
          );
        })}
      </ol>
      {result.data.next_offset !== null ? (
        <div className="mt-4 flex justify-end">
          <Button asChild variant="outline" size="sm">
            <Link href={`/studio/documents?${more}`}>More results</Link>
          </Button>
        </div>
      ) : null}
    </>
  );
}

async function Inventory({ cursor, org, canUpload }: { cursor?: string; org: string; canUpload: boolean }) {
  const qs = new URLSearchParams({ limit: "50" });
  if (cursor && CURSOR.test(cursor)) qs.set("cursor", cursor);
  const page = await call<DocumentList>(`/v1/documents?${qs}`, { org, service: "data" });
  if (!page.ok) return <ApiState result={page} returnTo="/studio/documents" />;
  const items = page.data.items;
  if (items.length === 0) {
    return (
      <EmptyState
        title="No documents yet"
        description="Upload a PDF, a Word file, slides, a web page or a scan. Its text becomes searchable here, and its tables become datasets."
        action={
          canUpload ? (
            <Button asChild size="sm">
              <Link href="/sources/upload">Upload files</Link>
            </Button>
          ) : undefined
        }
      />
    );
  }
  return (
    <>
      <Table aria-label="Documents">
        <THead>
          <TR>
            <TH>Document</TH>
            <TH>From</TH>
            <TH className="text-right">Length</TH>
            <TH>Search</TH>
            <TH>Added</TH>
          </TR>
        </THead>
        <TBody>
          {items.map((d: DocumentSummary) => (
            <TR key={d.id}>
              <TD className="max-w-sm truncate font-medium">
                <Link href={`/studio/documents/${d.id}`} className="hover:underline" title={documentName(d)}>
                  {documentName(d)}
                </Link>
              </TD>
              <TD className="max-w-xs truncate text-muted-foreground" title={documentOrigin(d)}>
                {documentOrigin(d) ?? "—"}
              </TD>
              <TD className="whitespace-nowrap text-right tabular-nums">{pageCount(d.unit, d.page_count) ?? `${formatNumber(d.block_count)} blocks`}</TD>
              <TD>{d.truncated ? <Badge tone="warning">Partly</Badge> : <Badge tone="success">Searchable</Badge>}</TD>
              <TD className="whitespace-nowrap text-muted-foreground">{relativeTime(d.created_at)}</TD>
            </TR>
          ))}
        </TBody>
      </Table>
      {page.data.next_cursor ? (
        <div className="mt-4 flex justify-end">
          <Button asChild variant="outline" size="sm">
            <Link href={`/studio/documents?cursor=${encodeURIComponent(page.data.next_cursor)}`}>Older</Link>
          </Button>
        </div>
      ) : null}
    </>
  );
}
