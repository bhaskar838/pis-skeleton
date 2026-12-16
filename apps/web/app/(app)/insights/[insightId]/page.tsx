import type { FeedInsight, Team } from "@dcs/api-client";
import { EmptyState, ForbiddenState, PageHeader } from "@dcs/ui";
import type { Metadata } from "next";
import Link from "next/link";
import { notFound } from "next/navigation";

import { ApiState } from "@/components/api-state";
import { FeedCard } from "@/components/insights/feed-view";
import { call } from "@/lib/api";
import { requireContext } from "@/lib/context";
import { INSIGHT_ID } from "@/lib/feed";
import { can } from "@/lib/org";
import { BASIC, type Deciding, ELEVATED, namesOf } from "@/lib/proposals";

import { decideProposal, pinInsight } from "../actions";

export const metadata: Metadata = { title: "Insight" };

// T-06's internal share link (P3-T8c2, ADR-0107): one insight, for the members of its organisation only. Another
// organisation's, or one that does not exist, is not found: the data-api reads the signed-in person's tenant only.
export default async function InsightPage({ params }: { params: Promise<{ insightId: string }> }) {
  const { me, membership } = await requireContext();
  if (!can(membership, "insights:read")) return <ForbiddenState />;
  const { insightId } = await params;
  if (!INSIGHT_ID.test(insightId)) notFound();
  const org = membership.org_id;
  const [found, team] = await Promise.all([
    call<FeedInsight>(`/v1/insights/${insightId}`, { org, service: "data" }),
    can(membership, "members:read") ? call<Team>(`/v1/orgs/${org}/members`, { org }) : Promise.resolve(null),
  ]);
  const href = `/insights/${insightId}`;
  if (!found.ok) {
    if (found.status === 404) {
      return (
        <>
          <PageHeader title="Insight" />
          <EmptyState
            title="No such insight"
            description="It does not exist in your organisation. If someone shared this link, they may belong to another organisation."
          />
        </>
      );
    }
    return <ApiState result={found} returnTo={href} />;
  }
  const who = { me: me.user.id, names: team?.ok ? namesOf(team.data.members) : {} };
  const deciding: Deciding = { basic: can(membership, BASIC), elevated: can(membership, ELEVATED), ...who };
  return (
    <>
      <PageHeader title={found.data.title} description={found.data.tool_id} />
      <div className="max-w-4xl space-y-4">
        <p className="text-sm">
          <Link href="/insights" className="text-primary underline-offset-4 hover:underline">
            All insights
          </Link>
        </p>
        <FeedCard
          item={found.data}
          locale={{}}
          who={who}
          pin={can(membership, "insights:pin") ? pinInsight : undefined}
          decideWith={{ deciding, decide: decideProposal }}
        />
      </div>
    </>
  );
}
