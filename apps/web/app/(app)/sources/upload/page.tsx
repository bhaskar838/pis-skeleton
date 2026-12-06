import type { InboundAddress, SftpAccess, UploadPage } from "@dcs/api-client";
import { ForbiddenState, PageHeader } from "@dcs/ui";
import type { Metadata } from "next";

import { ApiState } from "@/components/api-state";
import { EmailIn } from "@/components/ingest/email-in";
import { SftpAccessCard } from "@/components/ingest/sftp-access";
import { UploadCentre } from "@/components/ingest/upload-centre";
import { call } from "@/lib/api";
import { requireContext } from "@/lib/context";
import { can } from "@/lib/org";

import {
  addSftpKey,
  createInboundAddress,
  reingestUpload,
  revokeSftpKey,
  rotateInboundAddress,
  setAllowedSenders,
  setInboundStatus,
  startUpload,
} from "./actions";

export const metadata: Metadata = { title: "Upload files" };

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

// S-05: upload centre with live processing status, the e-mail-in address (P1-T9a) and the SFTP drop (P1-T9b).
export default async function UploadCentrePage({ searchParams }: { searchParams: Promise<{ cursor?: string }> }) {
  const { membership } = await requireContext();
  if (!can(membership, "sources:read")) return <ForbiddenState />;
  const { cursor } = await searchParams;
  const qs = new URLSearchParams({ limit: "30" });
  if (cursor && UUID.test(cursor)) qs.set("cursor", cursor);
  const [page, inbound, sftp] = await Promise.all([
    call<UploadPage>(`/v1/uploads?${qs}`, { org: membership.org_id }),
    call<InboundAddress>("/v1/inbound-address", { org: membership.org_id }),
    call<SftpAccess>("/v1/sftp", { org: membership.org_id }),
  ]);
  if (!page.ok) return <ApiState result={page} returnTo="/sources/upload" />;
  const canWrite = can(membership, "sources:write");
  // 404: no address yet. Any other failure hides the card rather than offering to create a second address.
  const address = inbound.ok ? inbound.data : inbound.status === 404 ? null : undefined;
  return (
    <>
      <PageHeader title="Upload files" description="Send spreadsheets and data files. We check them, keep the originals and read their tables." />
      {address !== undefined ? (
        <div className="mb-6">
          <EmailIn
            address={address}
            canWrite={canWrite}
            create={createInboundAddress}
            rotate={rotateInboundAddress}
            saveSenders={setAllowedSenders}
            setStatus={setInboundStatus}
          />
        </div>
      ) : null}
      {sftp.ok ? (
        <div className="mb-6">
          <SftpAccessCard access={sftp.data} canWrite={canWrite} addKey={addSftpKey} revokeKey={revokeSftpKey} />
        </div>
      ) : null}
      <UploadCentre
        orgId={membership.org_id}
        uploads={page.data.items}
        canWrite={canWrite}
        canViewDatasets={can(membership, "studio:read")}
        realtimeUrl={process.env.NEXT_PUBLIC_REALTIME_URL}
        olderHref={page.data.next_cursor ? `/sources/upload?cursor=${encodeURIComponent(page.data.next_cursor)}` : undefined}
        start={startUpload}
        reingest={reingestUpload}
      />
    </>
  );
}
