import type { AcquisitionPlan } from "@dcs/api-client";
import { ForbiddenState, PageHeader } from "@dcs/ui";
import type { Metadata } from "next";

import { ApiState } from "@/components/api-state";
import { PlanView } from "@/components/onboarding/plan-view";
import { call } from "@/lib/api";
import { requireContext } from "@/lib/context";
import { can } from "@/lib/org";

import { markPlanItem, takeSuggestion } from "../actions";
import { OnboardingSteps } from "../steps";

export const metadata: Metadata = { title: "Your plan" };

// O-03 (P4-T9b, ADR-0145): the Acquisition Plan as the API made it, a checklist per tool.
export default async function OnboardingPlanPage() {
  const { membership } = await requireContext();
  if (!can(membership, "sources:read")) return <ForbiddenState />;
  const plan = await call<AcquisitionPlan>("/v1/acquisition-plan", { org: membership.org_id });
  if (!plan.ok) return <ApiState result={plan} returnTo="/onboarding/plan" />;
  return (
    <>
      <OnboardingSteps current={3} />
      <PageHeader title="Your plan" description="How DCS brings each tool's data, and what is left to do." />
      <PlanView
        items={plan.data.items}
        canEdit={can(membership, "sources:write")}
        take={takeSuggestion}
        mark={markPlanItem}
      />
    </>
  );
}
