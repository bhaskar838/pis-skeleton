import type { DrpSnapshot } from "@dcs/api-client";
import { EmptyState, ErrorState, ForbiddenState, PageHeader } from "@dcs/ui";
import type { Metadata } from "next";

import { ApiState } from "@/components/api-state";
import { ReadinessReport } from "@/components/readiness/readiness-report";
import { call } from "@/lib/api";
import { requireContext } from "@/lib/context";
import { can } from "@/lib/org";
import { domainRows, isDrp } from "@/lib/readiness";

export const metadata: Metadata = { title: "Data readiness" };

// D-09 (basic): the latest Data Readiness Profile, made after every load and replay (ADR-0070).
export default async function ReadinessPage() {
  const { membership } = await requireContext();
  if (!can(membership, "studio:read")) return <ForbiddenState />;
  const snapshot = await call<DrpSnapshot>("/v1/drp", { org: membership.org_id, service: "data" });
  const header = (
    <PageHeader
      title="Data readiness"
      description="What your data covers today, how far back it goes and how complete it is, and what to connect next."
    />
  );
  if (!snapshot.ok) {
    if (snapshot.status === 404) {
      return (
        <>
          {header}
          <EmptyState
            title="No readiness profile yet"
            description="It is made when the first dataset is loaded into the business model: upload a file, then accept its mapping."
          />
        </>
      );
    }
    return <ApiState result={snapshot} returnTo="/studio/readiness" />;
  }
  const drp = snapshot.data.drp;
  if (!isDrp(drp)) {
    return (
      <>
        {header}
        <ErrorState title="This profile cannot be shown" description="It was made by a newer version of the platform." />
      </>
    );
  }
  return (
    <>
      {header}
      <ReadinessReport drp={drp} domains={domainRows(drp)} />
    </>
  );
}
