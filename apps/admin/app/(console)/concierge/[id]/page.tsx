import type { Schemas } from "@dcs/api-client";
import { Card, CardContent, CardHeader, CardTitle, Notice, PageHeader } from "@dcs/ui";
import type { Metadata } from "next";
import Link from "next/link";
import { notFound } from "next/navigation";

import { ApiState } from "@/components/api-state";
import { CaseUpdateForm } from "@/components/case-update-form";
import { CaseFacts, CaseHistory } from "@/components/concierge";
import { call } from "@/lib/api";
import { isFinal, kindLabel } from "@/lib/concierge";

export const metadata: Metadata = { title: "Concierge case" };

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

// M-08: one case, its facts and history; staff with platform:concierge:write change its status or take it.
export default async function CasePage({ params }: { params: Promise<{ id: string }> }) {
  const { id } = await params;
  if (!UUID.test(id)) notFound();
  const [detail, me] = await Promise.all([call<Schemas["CaseDetail"]>(`/v1/admin/concierge/${id}`), call<Schemas["StaffMeOut"]>("/v1/admin/me")]);
  if (!detail.ok) return <ApiState result={detail} />;
  const c = detail.data;
  const canWrite = me.ok && me.data.permissions.includes("platform:concierge:write") && !isFinal(c.status);
  return (
    <>
      <nav aria-label="Breadcrumb" className="mb-2 text-sm">
        <Link href="/concierge" className="text-muted-foreground hover:underline">
          Concierge queue
        </Link>
      </nav>
      <PageHeader title={`${kindLabel(c.kind)} · ${c.org_name}`} description={`Case ${c.id}`} />
      {c.kind === "mapping_help" ? (
        <div className="mb-4">
          <Notice>Staff see the mapping&apos;s counts and CBM names only. Looking at the tenant&apos;s data needs an approved break-glass ticket.</Notice>
        </div>
      ) : null}
      <CaseFacts data={c} />
      <div className="mt-4 grid gap-4 md:grid-cols-2">
        <Card>
          <CardHeader>
            <CardTitle>History</CardTitle>
          </CardHeader>
          <CardContent>
            <CaseHistory data={c} />
          </CardContent>
        </Card>
        {canWrite ? (
          <Card>
            <CardHeader>
              <CardTitle>Work on it</CardTitle>
            </CardHeader>
            <CardContent>
              <CaseUpdateForm caseId={c.id} status={c.status} assigned={c.assignee !== null} />
            </CardContent>
          </Card>
        ) : null}
      </div>
    </>
  );
}
