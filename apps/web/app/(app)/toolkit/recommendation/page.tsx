import type { Recommendation, ToolActivationList } from "@dcs/api-client";
import { EmptyState, ForbiddenState, PageHeader } from "@dcs/ui";
import type { Metadata } from "next";

import { ApiState } from "@/components/api-state";
import { AssessButton } from "@/components/toolkit/recommendation-actions";
import { RecommendationView } from "@/components/toolkit/recommendation-view";
import { call } from "@/lib/api";
import { requireContext } from "@/lib/context";
import { can } from "@/lib/org";

import { activateTool, assessAgain } from "./actions";

export const metadata: Metadata = { title: "Toolkit" };

const PAGE = "/toolkit/recommendation";

// T-01 (SPEC §9.2): the tools chosen for this business from its data and profile (P3-T9a; ADR-0091 to ADR-0093).
export default async function RecommendationPage() {
  const { membership } = await requireContext();
  if (!can(membership, "tools:read")) return <ForbiddenState />;
  const org = membership.org_id;
  const [recommendation, toolkit] = await Promise.all([
    call<Recommendation>("/v1/toolkit/recommendation", { org }),
    call<ToolActivationList>("/v1/toolkit/activations", { org }),
  ]);
  const header = (
    <PageHeader
      title="Your toolkit"
      description="Tools chosen for your business from its data and its profile, and why. Connect more data to unlock more."
      actions={recommendation.ok ? <AssessButton assess={assessAgain} /> : undefined}
    />
  );
  if (!recommendation.ok) {
    if (recommendation.status === 404) {
      return (
        <>
          {header}
          <EmptyState
            title="No recommendation yet"
            description="Your business is assessed after its first data load, and whenever its data or profile changes."
            action={<AssessButton assess={assessAgain} label="Assess now" />}
          />
        </>
      );
    }
    return <ApiState result={recommendation} returnTo={PAGE} />;
  }
  if (!toolkit.ok) return <ApiState result={toolkit} returnTo={PAGE} />;
  return (
    <>
      {header}
      <RecommendationView
        recommendation={recommendation.data}
        toolkit={toolkit.data}
        canManage={can(membership, "tools:manage")}
        activate={activateTool}
      />
    </>
  );
}
