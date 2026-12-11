import type { Schemas } from "@dcs/api-client";
import { PageHeader } from "@dcs/ui";
import type { Metadata } from "next";

import { ApiState } from "@/components/api-state";
import { CaseQueue } from "@/components/concierge";
import { call } from "@/lib/api";
import { tabOf } from "@/lib/concierge";

export const metadata: Metadata = { title: "Concierge queue" };

const KIND = /^[a-z][a-z_]{1,39}$/;
const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

// M-08 (Cabin): the work that waits for DCS staff across tenants, newest first.
export default async function ConciergePage({ searchParams }: { searchParams: Promise<{ status?: string; kind?: string; cursor?: string }> }) {
  const params = await searchParams;
  const tab = tabOf(params.status);
  const kind = params.kind && KIND.test(params.kind) ? params.kind : null;
  const q = new URLSearchParams({ status: tab });
  if (kind) q.set("kind", kind);
  if (params.cursor && UUID.test(params.cursor)) q.set("cursor", params.cursor);
  const cases = await call<Schemas["CaseList"]>(`/v1/admin/concierge?${q.toString()}`);
  if (!cases.ok) return <ApiState result={cases} />;
  return (
    <>
      <PageHeader
        title="Concierge queue"
        description="Files nobody can read automatically yet, and people who asked the DCS team about a mapping. Counts and names of formats and CBM fields: never the tenant's data."
      />
      <CaseQueue data={cases.data} tab={tab} kind={kind} />
    </>
  );
}
