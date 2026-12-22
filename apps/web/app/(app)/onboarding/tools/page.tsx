import type { AcquisitionPlan } from "@dcs/api-client";
import { ForbiddenState, PageHeader } from "@dcs/ui";
import type { Metadata } from "next";

import { ApiState } from "@/components/api-state";
import { ToolPicker } from "@/components/onboarding/tool-picker";
import { call } from "@/lib/api";
import { requireContext } from "@/lib/context";
import { can } from "@/lib/org";
import { draftsFromPlan } from "@/lib/plan";

import { savePlan, searchTools } from "../actions";
import { OnboardingSteps } from "../steps";

export const metadata: Metadata = { title: "Your tools" };

// O-02 (P4-T9b, ADR-0145): "What do you use?" The list starts from the plan as it stands; "Make my plan" sends it.
export default async function OnboardingToolsPage() {
  const { membership } = await requireContext();
  if (!can(membership, "sources:read")) return <ForbiddenState />;
  const plan = await call<AcquisitionPlan>("/v1/acquisition-plan", { org: membership.org_id });
  if (!plan.ok) return <ApiState result={plan} returnTo="/onboarding/tools" />;
  return (
    <>
      <OnboardingSteps current={2} />
      <PageHeader
        title="What do you use?"
        description="List the apps and software your business runs on. DCS works out how to bring each one's data."
      />
      <ToolPicker
        initial={draftsFromPlan(plan.data.items)}
        search={searchTools}
        save={savePlan}
        canEdit={can(membership, "sources:write")}
      />
    </>
  );
}
