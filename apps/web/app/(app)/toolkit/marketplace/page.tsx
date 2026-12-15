import type { OfferedToolList, Recommendation, ToolActivationList } from "@dcs/api-client";
import { ForbiddenState, PageHeader } from "@dcs/ui";
import type { Metadata } from "next";

import { ApiState } from "@/components/api-state";
import { MarketplaceView } from "@/components/toolkit/marketplace-view";
import { call } from "@/lib/api";
import { requireContext } from "@/lib/context";
import { marketApiPath, marketHref, readFilters } from "@/lib/marketplace";
import { can } from "@/lib/org";

export const metadata: Metadata = { title: "Marketplace" };

type Search = { q?: string | string[]; category?: string | string[] };

// T-02 (SPEC §9.2): every tool offered, with where each stands for this business (P3-T9b2; ADR-0096, ADR-0097).
export default async function MarketplacePage({ searchParams }: { searchParams: Promise<Search> }) {
  const { membership } = await requireContext();
  if (!can(membership, "tools:read")) return <ForbiddenState />;
  const filters = readFilters(await searchParams);
  const org = membership.org_id;
  const [list, recommendation, toolkit] = await Promise.all([
    call<OfferedToolList>(marketApiPath(filters), { org }),
    call<Recommendation>("/v1/toolkit/recommendation", { org }),
    call<ToolActivationList>("/v1/toolkit/activations", { org }),
  ]);
  const here = marketHref(filters);
  if (!list.ok) return <ApiState result={list} returnTo={here} />;
  if (!toolkit.ok) return <ApiState result={toolkit} returnTo={here} />;
  if (!recommendation.ok && recommendation.status !== 404) return <ApiState result={recommendation} returnTo={here} />;
  return (
    <>
      <PageHeader
        title="Marketplace"
        description="Every tool available to your business. Its badge says whether it suits your data and profile, from your latest assessment."
      />
      <MarketplaceView
        list={list.data}
        filters={filters}
        items={recommendation.ok ? recommendation.data.items : []}
        activations={toolkit.data.items}
        addonsFree={toolkit.data.addons_free}
      />
    </>
  );
}
