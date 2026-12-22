import type { DatasetList, DrpSnapshot, Recommendation, ReviewList, Source } from "@dcs/api-client";
import { Badge, Notice, PageHeader } from "@dcs/ui";
import type { Metadata } from "next";
import Link from "next/link";

import { StatusTimeline } from "@/components/onboarding/status-timeline";
import { LiveRefresh } from "@/components/shell/live";
import { call } from "@/lib/api";
import { requireContext } from "@/lib/context";
import { EVENTS, finished, needsYou, stages } from "@/lib/onboarding";
import { can } from "@/lib/org";
import type { ApiResult } from "@/lib/problem";

import { OnboardingSteps } from "../steps";

export const metadata: Metadata = { title: "Getting ready" };

const DATASETS = 200;
const REVIEWS = 50;

function ok<T>(r: ApiResult<T> | null): T | null {
  return r?.ok ? r.data : null;
}

// O-05 (P4-T9d, ADR-0146): from connected to toolkit ready, each stage from the API that counts it, read again when an
// event about one arrives. A stage the person may not read is hidden.
export default async function OnboardingStatusPage() {
  const { membership } = await requireContext();
  const org = membership.org_id;
  const active = membership.org_status === "active";
  const when = (permission: string) => active && can(membership, permission);
  const [sources, datasets, reviews, drp, recommendation] = await Promise.all([
    when("sources:read") ? call<Source[]>("/v1/sources", { org }) : null,
    when("studio:read")
      ? call<DatasetList>(`/v1/datasets?limit=${DATASETS}`, { org, service: "data" })
      : null,
    when("studio:read")
      ? call<ReviewList>(`/v1/reviews?status=open&limit=${REVIEWS}`, { org, service: "data" })
      : null,
    when("studio:read") ? call<DrpSnapshot>("/v1/drp", { org, service: "data" }) : null,
    when("tools:read") ? call<Recommendation>("/v1/toolkit/recommendation", { org }) : null,
  ]);
  const list = stages({
    sources: ok(sources),
    datasets: ok(datasets)?.items ?? null,
    reviews: ok(reviews),
    drp: ok(drp),
    drpReadable: drp !== null,
    recommendation: ok(recommendation),
    recommendationReadable: recommendation !== null,
  });
  const waiting = needsYou(list);
  return (
    <>
      <OnboardingSteps current={4} />
      <PageHeader
        title="Getting your data ready"
        description="From the first source to a toolkit that fits your data. This page follows along as it happens."
        actions={waiting > 0 ? <Badge tone="warning">Needs you: {waiting}</Badge> : undefined}
      />
      {finished(list) ? (
        <div className="mb-4">
          <Notice tone="success">
            Your toolkit is ready.{" "}
            <Link href="/toolkit/recommendation" className="underline underline-offset-4">
              See what fits your data
            </Link>
          </Notice>
        </div>
      ) : null}
      <StatusTimeline stages={list} />
      <LiveRefresh orgId={org} events={EVENTS} realtimeUrl={process.env.NEXT_PUBLIC_REALTIME_URL} />
    </>
  );
}
