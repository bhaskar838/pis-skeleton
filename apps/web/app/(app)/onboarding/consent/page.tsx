import type { Consent } from "@dcs/api-client";
import { ForbiddenState, PageHeader } from "@dcs/ui";
import type { Metadata } from "next";

import { saveConsent } from "@/app/actions";
import { ApiState } from "@/components/api-state";
import { ConsentForm } from "@/components/onboarding/consent-form";
import { call } from "@/lib/api";
import { requireContext } from "@/lib/context";
import { can } from "@/lib/org";

import { OnboardingSteps } from "../steps";

export const metadata: Metadata = { title: "Data processing" };

// O-04: the data processing agreement, AI mode and retention (ADR-0038). Owners accept; others see what was agreed.
export default async function OnboardingConsentPage() {
  const { membership } = await requireContext();
  if (!can(membership, "org:read")) return <ForbiddenState />;
  const consent = await call<Consent>("/v1/consent", { org: membership.org_id });
  if (!consent.ok) return <ApiState result={consent} returnTo="/onboarding/consent" />;
  const first = !consent.data.accepted;
  return (
    <>
      {first ? <OnboardingSteps current={1} /> : null}
      <PageHeader
        title="Data processing"
        description="Before you send data: the agreement that covers it, whether AI may help, and how long we keep your files."
      />
      <ConsentForm
        consent={consent.data}
        orgName={membership.org_name}
        canEdit={can(membership, "governance:write")}
        action={saveConsent}
        next={first ? "/onboarding/tools" : undefined}
      />
    </>
  );
}
