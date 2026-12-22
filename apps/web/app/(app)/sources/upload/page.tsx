import type { Consent, InboundAddress, SftpAccess, UploadPage } from "@dcs/api-client";
import { ForbiddenState, Notice, PageHeader } from "@dcs/ui";
import type { Metadata } from "next";
import Link from "next/link";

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
// Files need an accepted data processing agreement (ADR-0038); the channels can be set up before it is.
export default async function UploadCentrePage({ searchParams }: { searchParams: Promise<{ cursor?: string }> }) {
  const { membership } = await requireContext();
  if (!can(membership, "sources:read")) return <ForbiddenState />;
  const { cursor } = await searchParams;
  const qs = new URLSearchParams({ limit: "30" });
  if (cursor && UUID.test(cursor)) qs.set("cursor", cursor);
  const [page, inbound, sftp, consent] = await Promise.all([
    call<UploadPage>(`/v1/uploads?${qs}`, { org: membership.org_id }),
    call<InboundAddress>("/v1/inbound-address", { org: membership.org_id }),
    call<SftpAccess>("/v1/sftp", { org: membership.org_id }),
    call<Consent>("/v1/consent", { org: membership.org_id }),
  ]);
  if (!page.ok) return <ApiState result={page} returnTo="/sources/upload" />;
  const canWrite = can(membership, "sources:write");
  // If the consent can't be read, the API still refuses files without it; the page doesn't guess.
  const needsConsent = consent.ok && !consent.data.accepted;
  // 404: no address yet. Any other failure hides the card rather than offering to create a second address.
  const address = inbound.ok ? inbound.data : inbound.status === 404 ? null : undefined;
  return (
    <>
      <PageHeader title="Upload files" description="Send spreadsheets and data files. We check them, keep the originals and read their tables." />
      <p className="mb-6 text-sm text-muted-foreground">
        Files in a cloud drive? Connect{" "}
        <Link href="/sources/new/api/google_drive" className="text-primary underline-offset-4 hover:underline">
          Google Drive
        </Link>
        ,{" "}
        <Link href="/sources/new/api/onedrive" className="text-primary underline-offset-4 hover:underline">
          OneDrive or SharePoint
        </Link>{" "}
        or{" "}
        <Link href="/sources/new/api/dropbox" className="text-primary underline-offset-4 hover:underline">
          Dropbox
        </Link>{" "}
        and pick them: DCS reads them again whenever they change.
      </p>
      {needsConsent ? (
        <div className="mb-6" data-testid="consent-required">
          <Notice tone="warning">
            No files can be sent until an owner accepts the data processing agreement.{" "}
            {can(membership, "governance:write") ? (
              <Link href="/onboarding/consent" className="font-medium underline">
                Review and accept it
              </Link>
            ) : (
              "Ask an owner of your organisation to accept it."
            )}{" "}
            You can still set up the e-mail address and SFTP keys now.
          </Notice>
        </div>
      ) : null}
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
        canWrite={canWrite && !needsConsent}
        canViewDatasets={can(membership, "studio:read")}
        realtimeUrl={process.env.NEXT_PUBLIC_REALTIME_URL}
        olderHref={page.data.next_cursor ? `/sources/upload?cursor=${encodeURIComponent(page.data.next_cursor)}` : undefined}
        start={startUpload}
        reingest={reingestUpload}
      />
    </>
  );
}
