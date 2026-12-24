import type {
  BridgeAgent,
  Consent,
  DrpSnapshot,
  InsightFeed,
  Membership,
  Org,
  ProposalList,
  Recommendation,
  ReviewList,
  Source,
  ToolActivationList,
} from "@dcs/api-client";
import { Badge, Card, CardContent, CardDescription, CardHeader, CardTitle, Notice, PageHeader } from "@dcs/ui";
import type { Metadata } from "next";

import { AttentionPanel, HealthStrip, InsightsPanel, ToolkitPanel } from "@/components/home/home-panels";
import { ProvisioningSteps } from "@/components/shell/live";
import { call } from "@/lib/api";
import { requireContext } from "@/lib/context";
import {
  attentionTasks,
  freshnessTile,
  qualityTile,
  readinessTile,
  sourcesTile,
  type Task,
  type Tile,
  toolkitSummary,
} from "@/lib/home";
import { t } from "@/lib/i18n";
import { can, regionLabel } from "@/lib/org";
import type { ApiResult } from "@/lib/problem";
import { BASIC, ELEVATED } from "@/lib/proposals";

export const metadata: Metadata = { title: "Home" };

const LATEST = 3;
const REVIEWS = 50;

function ok<T>(r: ApiResult<T> | null): T | null {
  return r?.ok ? r.data : null;
}

// H-01 (SPEC §9.2), in full since P3-T9d (ADR-0108): the pipeline health strip (sources, freshness, readiness, data
// quality), "Needs your attention", the toolkit summary and the latest insights. Each part reads only what the person
// may read, and only once the workspace is active.
export default async function HomePage() {
  const { me, membership } = await requireContext();
  const status = membership.org_status;
  const org = membership.org_id;
  const active = status === "active";
  const when = (permission: string) => active && can(membership, permission);
  const deciding = { basic: can(membership, BASIC), elevated: can(membership, ELEVATED) };
  const [setup, sources, computers, drp, reviews, activations, recommendation, insights, proposals] = await Promise.all([
    setupTasks(membership),
    when("sources:read") ? call<Source[]>("/v1/sources", { org }) : null,
    when("sources:read") ? call<BridgeAgent[]>("/v1/bridge/agents", { org }) : null,
    when("studio:read") ? call<DrpSnapshot>("/v1/drp", { org, service: "data" }) : null,
    when("studio:read") ? call<ReviewList>(`/v1/reviews?status=open&limit=${REVIEWS}`, { org, service: "data" }) : null,
    when("tools:read") ? call<ToolActivationList>("/v1/toolkit/activations", { org }) : null,
    when("tools:read") ? call<Recommendation>("/v1/toolkit/recommendation", { org }) : null,
    when("insights:read") ? call<InsightFeed>(`/v1/insights?scope=all&limit=${LATEST}`, { org, service: "data" }) : null,
    active && (deciding.basic || deciding.elevated)
      ? call<ProposalList>("/v1/proposals?status=open&limit=100", { org, service: "data" })
      : null,
  ]);
  const now = new Date();
  const snapshot = ok(drp);
  const sourceList = ok(sources);
  const tiles: Tile[] = [];
  if (sources) tiles.push(sourceList ? sourcesTile(sourceList, ok(computers)) : unavailable("Sources", "/sources"));
  if (sources || drp) tiles.push(freshnessTile(snapshot, sourceList, now));
  if (drp) tiles.push(readinessTile(snapshot), qualityTile(snapshot));

  const attention: Task[] = [];
  if (membership.mfa_required && !me.session_mfa) attention.push({ text: "Confirm two-factor authentication", href: "/auth/mfa" });
  attention.push(...setup);
  attention.push(
    ...attentionTasks({
      reviews: ok(reviews),
      sources: sourceList,
      computers: ok(computers),
      now,
      proposals: ok(proposals)?.items ?? null,
      deciding,
    }),
  );
  const toolkit = toolkitSummary(ok(activations), ok(recommendation));

  return (
    <>
      <PageHeader
        title={`${t("home.title")} · ${membership.org_name}`}
        description={`Data region: ${regionLabel(membership.region)}`}
        actions={<Badge tone={status === "active" ? "success" : status === "failed" ? "danger" : "warning"}>{status}</Badge>}
      />
      {status === "provisioning" ? (
        <Card className="mb-6">
          <CardHeader>
            <CardTitle>{t("home.provisioning")}</CardTitle>
            <CardDescription>{t("home.provisioning.body")}</CardDescription>
          </CardHeader>
          <CardContent>
            <ProvisioningSteps orgId={membership.org_id} realtimeUrl={process.env.NEXT_PUBLIC_REALTIME_URL} />
          </CardContent>
        </Card>
      ) : null}
      {status === "failed" ? (
        <div className="mb-6">
          <Notice tone="danger">
            <strong>{t("home.failed")}.</strong> {t("home.failed.body")}
          </Notice>
        </div>
      ) : null}

      <div className="space-y-4">
        <HealthStrip tiles={tiles} label={t("home.health")} />
        <div className="grid gap-4 md:grid-cols-2">
          <AttentionPanel title={t("home.attention")} empty={t("home.attention.empty")} tasks={attention} />
          {activations ? <ToolkitPanel title={t("home.toolkit")} empty={t("home.toolkit.empty")} lines={toolkit.lines} /> : null}
          {insights ? (
            <InsightsPanel
              title={t("home.insights")}
              empty={t("home.insights.empty")}
              items={ok(insights)?.items ?? []}
              now={now}
            />
          ) : null}
        </div>
      </div>
    </>
  );
}

function unavailable(title: string, href: string): Tile {
  return { title, value: "Not available", detail: "Try again shortly", tone: "warning", href };
}

/** "Finish setting up" (ADR-0038): the data processing agreement, then the business profile. */
async function setupTasks(membership: Membership): Promise<{ text: string; href: string }[]> {
  const [consent, org] = await Promise.all([
    call<Consent>("/v1/consent", { org: membership.org_id }),
    call<Org>(`/v1/orgs/${membership.org_id}`, { org: membership.org_id }),
  ]);
  const tasks: { text: string; href: string }[] = [];
  const owner = can(membership, "governance:write");
  if (consent.ok && !consent.data.accepted) {
    tasks.push({
      text: owner
        ? "Accept the data processing agreement: no files can be sent until you do"
        : "An owner must accept the data processing agreement before files can be sent",
      href: "/onboarding/consent",
    });
  } else if (consent.ok && consent.data.needs_review && owner) {
    tasks.push({ text: `Review version ${consent.data.dpa.version} of the data processing agreement`, href: "/onboarding/consent" });
  }
  if (org.ok && Object.keys(org.data.business_profile ?? {}).length === 0 && can(membership, "org:write")) {
    tasks.push({ text: "Tell us about your business so we can recommend the right tools", href: "/onboarding/profile" });
  }
  return tasks;
}
