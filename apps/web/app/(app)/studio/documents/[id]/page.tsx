import type { DocumentChunkPage, DocumentDetail } from "@dcs/api-client";
import { Button, ForbiddenState, formatNumber, Input, Notice, PageHeader, relativeTime } from "@dcs/ui";
import type { Metadata } from "next";
import Link from "next/link";
import { notFound } from "next/navigation";

import { ApiState } from "@/components/api-state";
import { DocumentText } from "@/components/documents/document-text";
import { call } from "@/lib/api";
import { requireContext } from "@/lib/context";
import { documentName, documentOrigin, pageCount } from "@/lib/documents";
import { tableLocation } from "@/lib/ingest";
import { can } from "@/lib/org";

export const metadata: Metadata = { title: "Document" };

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
const AFTER = /^\d{1,9}$/;
const PAGE = 300;

// D-04: one document: its tables (datasets) and its text in reading order.
export default async function DocumentPage({ params, searchParams }: { params: Promise<{ id: string }>; searchParams: Promise<{ after?: string }> }) {
  const { membership } = await requireContext();
  if (!can(membership, "studio:read")) return <ForbiddenState />;
  const { id } = await params;
  if (!UUID.test(id)) notFound();
  const { after } = await searchParams;
  const cursor = after && AFTER.test(after) ? Number(after) : 0;
  const org = membership.org_id;
  const [detail, text] = await Promise.all([
    call<DocumentDetail>(`/v1/documents/${id}`, { org, service: "data" }),
    call<DocumentChunkPage>(`/v1/documents/${id}/chunks?cursor=${cursor}&limit=${PAGE}`, { org, service: "data" }),
  ]);
  if (!detail.ok) return <ApiState result={detail} returnTo={`/studio/documents/${id}`} />;
  const d = detail.data;
  const facts = [documentOrigin(d), pageCount(d.unit, d.page_count), `added ${relativeTime(d.created_at)}`].filter(Boolean);

  return (
    <>
      <nav aria-label="Breadcrumb" className="mb-2 text-sm">
        <Link href="/studio/documents" className="text-muted-foreground hover:underline">
          Documents
        </Link>
      </nav>
      <PageHeader title={documentName(d)} description={facts.join(" · ")} />
      {d.truncated ? (
        <Notice tone="warning">
          Only the first {formatNumber(d.char_count)} characters of this document are searchable. All of its text is in{" "}
          <Link href={`/studio/datasets/${d.dataset_id}`} className="underline">
            its text dataset
          </Link>
          .
        </Notice>
      ) : null}
      <form className="mt-4 flex flex-wrap items-end gap-2" method="get" action="/studio/documents" role="search">
        <Input name="q" placeholder="Search this document" className="w-80 max-w-full" aria-label="Search this document" maxLength={500} />
        <input type="hidden" name="document_id" value={d.id} />
        <Button type="submit" variant="outline">
          Search
        </Button>
      </form>

      <section className="mt-6" aria-labelledby="tables-heading">
        <h2 id="tables-heading" className="mb-2 text-lg font-semibold">
          Tables
        </h2>
        {d.tables.length === 0 ? (
          <p className="text-sm text-muted-foreground">No tables were found in this document.</p>
        ) : (
          <ul className="space-y-1 text-sm">
            {d.tables.map((t) => {
              const where = tableLocation(withoutOrigin(t.source_locator));
              return (
                <li key={t.dataset_id}>
                  <Link href={`/studio/datasets/${t.dataset_id}`} className="font-medium hover:underline">
                    {t.name}
                  </Link>{" "}
                  <span className="text-muted-foreground">
                    · {formatNumber(t.row_count)} rows{where ? ` · ${where}` : ""}
                  </span>
                </li>
              );
            })}
          </ul>
        )}
        <p className="mt-2 text-sm">
          <Link href={`/studio/datasets/${d.dataset_id}`} className="text-muted-foreground hover:underline">
            The text as a dataset, block by block
          </Link>
        </p>
      </section>

      <section className="mt-8" aria-labelledby="text-heading">
        <h2 id="text-heading" className="mb-3 text-lg font-semibold">
          Text
        </h2>
        {!text.ok ? (
          <ApiState result={text} returnTo={`/studio/documents/${id}`} />
        ) : text.data.chunks.length === 0 ? (
          <p className="text-sm text-muted-foreground">No text was found in this document.</p>
        ) : (
          <>
            {cursor > 0 ? (
              <p className="mb-4 text-sm">
                <Link href={`/studio/documents/${d.id}`} className="text-muted-foreground hover:underline">
                  From the beginning
                </Link>
              </p>
            ) : null}
            <DocumentText chunks={text.data.chunks} unit={d.unit} />
            {text.data.next_cursor !== null ? (
              <div className="mt-6 flex justify-end">
                <Button asChild variant="outline" size="sm">
                  <Link href={`/studio/documents/${d.id}?after=${text.data.next_cursor}`}>Continue reading</Link>
                </Button>
              </div>
            ) : null}
          </>
        )}
      </section>
    </>
  );
}

/** The file is in the page header already; a table's location is its page and number. */
function withoutOrigin(locator: Record<string, unknown>): Record<string, unknown> {
  const { file: _file, archive_member: _member, ...rest } = locator;
  return rest;
}
