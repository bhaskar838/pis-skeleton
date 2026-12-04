import type { UploadPage } from "@dcs/api-client";
import { ForbiddenState, PageHeader } from "@dcs/ui";
import type { Metadata } from "next";

import { ApiState } from "@/components/api-state";
import { UploadCentre } from "@/components/ingest/upload-centre";
import { call } from "@/lib/api";
import { requireContext } from "@/lib/context";
import { can } from "@/lib/org";

import { reingestUpload, startUpload } from "./actions";

export const metadata: Metadata = { title: "Upload files" };

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

// S-05: upload centre with live processing status.
export default async function UploadCentrePage({ searchParams }: { searchParams: Promise<{ cursor?: string }> }) {
  const { membership } = await requireContext();
  if (!can(membership, "sources:read")) return <ForbiddenState />;
  const { cursor } = await searchParams;
  const qs = new URLSearchParams({ limit: "30" });
  if (cursor && UUID.test(cursor)) qs.set("cursor", cursor);
  const page = await call<UploadPage>(`/v1/uploads?${qs}`, { org: membership.org_id });
  if (!page.ok) return <ApiState result={page} returnTo="/sources/upload" />;
  return (
    <>
      <PageHeader title="Upload files" description="Send spreadsheets and data files. We check them, keep the originals and read their tables." />
      <UploadCentre
        orgId={membership.org_id}
        uploads={page.data.items}
        canWrite={can(membership, "sources:write")}
        canViewDatasets={can(membership, "studio:read")}
        realtimeUrl={process.env.NEXT_PUBLIC_REALTIME_URL}
        olderHref={page.data.next_cursor ? `/sources/upload?cursor=${encodeURIComponent(page.data.next_cursor)}` : undefined}
        start={startUpload}
        reingest={reingestUpload}
      />
    </>
  );
}
