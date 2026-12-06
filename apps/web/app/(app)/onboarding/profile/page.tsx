import type { BusinessProfileOptions, Org } from "@dcs/api-client";
import { ForbiddenState, PageHeader } from "@dcs/ui";
import type { Metadata } from "next";

import { updateOrgProfile } from "@/app/actions";
import { ApiState } from "@/components/api-state";
import { BusinessProfileForm } from "@/components/onboarding/profile-form";
import { call } from "@/lib/api";
import { requireContext } from "@/lib/context";
import { can } from "@/lib/org";

import { OnboardingSteps } from "../steps";

export const metadata: Metadata = { title: "Your business" };

// O-01: business profile (ADR-0038). Every field is optional; "Skip for now" goes on to O-04.
export default async function OnboardingProfilePage() {
  const { membership } = await requireContext();
  if (!can(membership, "org:read")) return <ForbiddenState />;
  const [org, options] = await Promise.all([
    call<Org>(`/v1/orgs/${membership.org_id}`, { org: membership.org_id }),
    call<BusinessProfileOptions>("/v1/business-profile/options", { org: membership.org_id }),
  ]);
  if (!org.ok) return <ApiState result={org} returnTo="/onboarding/profile" />;
  if (!options.ok) return <ApiState result={options} returnTo="/onboarding/profile" />;
  return (
    <>
      <OnboardingSteps current={0} />
      <PageHeader
        title={`Tell us about ${org.data.name}`}
        description="We use this to recommend the right tools for your business. You can change it any time in Settings."
      />
      <BusinessProfileForm
        org={org.data}
        options={options.data}
        canEdit={can(membership, "org:write")}
        action={updateOrgProfile}
        next="/onboarding/consent"
      />
    </>
  );
}
