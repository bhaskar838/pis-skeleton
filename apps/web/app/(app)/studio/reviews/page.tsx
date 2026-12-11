import type { ReviewList } from "@dcs/api-client";
import { EmptyState, ForbiddenState, PageHeader } from "@dcs/ui";
import type { Metadata } from "next";
import Link from "next/link";

import { ApiState } from "@/components/api-state";
import { ReviewQueue } from "@/components/reviews/review-queue";
import { call } from "@/lib/api";
import { requireContext } from "@/lib/context";
import { can } from "@/lib/org";
import { kindLabel, queueHref, REVIEW_STATUSES, type ReviewStatus } from "@/lib/reviews";

import { decideMany } from "./actions";

export const metadata: Metadata = { title: "Reviews" };

const STATUS_LABEL: Record<ReviewStatus, string> = { open: "Open", resolved: "Resolved", dismissed: "Dismissed" };
const KINDS = ["mapping_spec", "dataset_unmapped"];
const PAGE = 100;

type Search = Promise<{ status?: string; kind?: string; cursor?: string }>;

// D-04: every item that waits for a person (mappings now; drift and data quality in later phases), most urgent first.
export default async function ReviewsPage({ searchParams }: { searchParams: Search }) {
  const { membership } = await requireContext();
  if (!can(membership, "studio:read")) return <ForbiddenState />;
  const search = await searchParams;
  const status: ReviewStatus = REVIEW_STATUSES.includes(search.status as ReviewStatus) ? (search.status as ReviewStatus) : "open";
  const kind = search.kind && KINDS.includes(search.kind) ? search.kind : null;
  const cursor = search.cursor && /^[A-Za-z0-9_-]{1,200}$/.test(search.cursor) ? search.cursor : null;

  const query = new URLSearchParams({ status, limit: String(PAGE) });
  if (kind) query.set("kind", kind);
  if (cursor) query.set("cursor", cursor);
  const page = await call<ReviewList>(`/v1/reviews?${query.toString()}`, { org: membership.org_id, service: "data" });
  if (!page.ok) return <ApiState result={page} returnTo="/studio/reviews" />;

  const tab = (active: boolean) =>
    `rounded-md px-3 py-1.5 text-sm ${active ? "bg-accent font-medium" : "text-muted-foreground hover:bg-muted"}`;

  return (
    <>
      <PageHeader
        title="Reviews"
        description="What waits for a person, most urgent first. Open a mapping to check it in the Workbench, or decide several at once."
      />
      <nav aria-label="Review status" className="mb-2 flex flex-wrap gap-1">
        {REVIEW_STATUSES.map((s) => (
          <Link key={s} href={queueHref(s, kind)} className={tab(s === status)} aria-current={s === status ? "page" : undefined}>
            {STATUS_LABEL[s]}
          </Link>
        ))}
      </nav>
      <nav aria-label="Review kind" className="mb-4 flex flex-wrap gap-1">
        <Link href={queueHref(status)} className={tab(kind === null)} aria-current={kind === null ? "page" : undefined}>
          Everything
        </Link>
        {KINDS.map((k) => (
          <Link key={k} href={queueHref(status, k)} className={tab(k === kind)} aria-current={k === kind ? "page" : undefined}>
            {kindLabel(k)}
          </Link>
        ))}
      </nav>
      {page.data.items.length === 0 ? (
        <EmptyState
          title={status === "open" ? "Nothing waits for a review" : `No ${STATUS_LABEL[status].toLowerCase()} items`}
          description={status === "open" ? "A mapping the system could not accept on its own shows here." : "Items move here once they are decided."}
        />
      ) : (
        <ReviewQueue
          key={`${status}:${kind ?? ""}:${cursor ?? ""}`}
          items={page.data.items}
          canDecide={status === "open" && can(membership, "mapping:approve")}
          decideMany={decideMany}
        />
      )}
      {page.data.next_cursor ? (
        <p className="mt-4">
          <Link href={queueHref(status, kind, page.data.next_cursor)} className="text-sm font-medium hover:underline">
            Older items
          </Link>
        </p>
      ) : null}
    </>
  );
}
