import type { InsightFeed, InsightTools, ProposalList, Team } from "@dcs/api-client";
import { EmptyState, ForbiddenState, PageHeader } from "@dcs/ui";
import type { Metadata } from "next";

import { ApiState } from "@/components/api-state";
import { FeedCard, FeedFilters, OlderLink, OpenProposals } from "@/components/insights/feed-view";
import { call } from "@/lib/api";
import { requireContext } from "@/lib/context";
import { feedQuery, filterText, isFiltered, PINNED_SHOWN, readFilter } from "@/lib/feed";
import { can } from "@/lib/org";
import { BASIC, type Deciding, ELEVATED, namesOf } from "@/lib/proposals";

import { decideProposal, pinInsight } from "./actions";

export const metadata: Metadata = { title: "Insights" };

const PAGE = "/insights";
const OPEN_SHOWN = 20;

// T-06 (SPEC §9.2): what the organisation's tools found, across tools, newest first: filters, pins for the whole
// organisation, an internal share link per insight, and the action proposals waiting for a decision, decided here by
// the people their level allows. Nothing is ever carried out (P3-T8c2, ADR-0107).
export default async function InsightsPage({
  searchParams,
}: {
  searchParams: Promise<Record<string, string | string[] | undefined>>;
}) {
  const { me, membership } = await requireContext();
  if (!can(membership, "insights:read")) return <ForbiddenState />;
  const filter = readFilter(await searchParams);
  const org = membership.org_id;
  const first = filter.cursor === null;
  const showPins = first && !filter.pinned;
  const [feed, pinned, open, tools, team] = await Promise.all([
    call<InsightFeed>(`/v1/insights?${feedQuery(filter)}`, { org, service: "data" }),
    showPins
      ? call<InsightFeed>(`/v1/insights?pinned=true&limit=${PINNED_SHOWN}`, { org, service: "data" })
      : Promise.resolve(null),
    first
      ? call<ProposalList>(`/v1/proposals?status=open&limit=${OPEN_SHOWN}`, { org, service: "data" })
      : Promise.resolve(null),
    call<InsightTools>("/v1/insights/tools", { org, service: "data" }),
    can(membership, "members:read") ? call<Team>(`/v1/orgs/${org}/members`, { org }) : Promise.resolve(null),
  ]);
  if (!feed.ok) return <ApiState result={feed} returnTo={PAGE} />;
  const locale = {};
  const names = team?.ok ? namesOf(team.data.members) : {};
  const who = { me: me.user.id, names };
  const deciding: Deciding = { basic: can(membership, BASIC), elevated: can(membership, ELEVATED), ...who };
  const decideWith = { deciding, decide: decideProposal };
  const pin = can(membership, "insights:pin") ? pinInsight : undefined;
  const pins = pinned?.ok ? pinned.data.items : [];
  const toolIds = tools.ok ? tools.data.items.map((t) => t.tool_id) : [];
  const card = (item: InsightFeed["items"][number]) => (
    <FeedCard key={item.id} item={item} locale={locale} who={who} pin={pin} decideWith={decideWith} />
  );

  return (
    <>
      <PageHeader
        title="Insights"
        description="What your tools found, newest first. Pin what everyone should keep in view; share a link with your team."
      />
      <div className="space-y-6">
        <FeedFilters filter={filter} tools={toolIds} />
        <div className="grid gap-6 lg:grid-cols-[1fr_22rem]">
          <div className="space-y-6">
            {pins.length > 0 ? (
              <section className="space-y-4" aria-labelledby="pinned">
                <h2 id="pinned" className="text-sm font-semibold">
                  Pinned
                </h2>
                {pins.map(card)}
              </section>
            ) : null}
            <section className="space-y-4" aria-labelledby="feed">
              <h2 id="feed" className="text-sm font-semibold">
                {filterText(filter)}
              </h2>
              {feed.data.items.length === 0 ? (
                <EmptyState
                  title={isFiltered(filter) ? "No insight matches" : "No insights yet"}
                  description={
                    isFiltered(filter)
                      ? "Try another filter, or clear them."
                      : "When a tool in your toolkit runs, what it finds appears here."
                  }
                />
              ) : (
                feed.data.items.map(card)
              )}
              <OlderLink filter={filter} cursor={feed.data.next_cursor} />
            </section>
          </div>
          {open?.ok ? (
            <aside>
              <OpenProposals
                items={open.data.items}
                more={open.data.next_cursor !== null}
                locale={locale}
                decideWith={decideWith}
              />
            </aside>
          ) : null}
        </div>
      </div>
    </>
  );
}
