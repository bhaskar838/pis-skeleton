import type { BusinessProfileOptions, Consent, Org } from "@dcs/api-client";
import { Badge, Button, Card, CardContent, CardDescription, CardHeader, CardTitle, ForbiddenState, PageHeader } from "@dcs/ui";
import type { Metadata } from "next";
import Link from "next/link";

import { updateOrgProfile } from "@/app/actions";
import { ApiState } from "@/components/api-state";
import { llmTitle, RETENTION, retentionValue } from "@/components/onboarding/consent-form";
import { BusinessProfileForm } from "@/components/onboarding/profile-form";
import { call } from "@/lib/api";
import { requireContext } from "@/lib/context";
import { can } from "@/lib/org";

export const metadata: Metadata = { title: "Organisation" };

// G-01: organisation profile (the O-01 form, ADR-0038) and a summary of what the organisation agreed to in O-04.
// Region is fixed at signup (data residency) and shown read-only.
export default async function OrgSettingsPage() {
  const { membership } = await requireContext();
  if (!can(membership, "org:read")) return <ForbiddenState />;
  const [org, options, consent] = await Promise.all([
    call<Org>(`/v1/orgs/${membership.org_id}`, { org: membership.org_id }),
    call<BusinessProfileOptions>("/v1/business-profile/options", { org: membership.org_id }),
    call<Consent>("/v1/consent", { org: membership.org_id }),
  ]);
  if (!org.ok) return <ApiState result={org} returnTo="/settings/org" />;
  if (!options.ok) return <ApiState result={options} returnTo="/settings/org" />;
  return (
    <>
      <PageHeader title="Organisation" description="Business profile used to tailor your toolkit." />
      <div className="flex flex-col gap-6">
        <BusinessProfileForm org={org.data} options={options.data} canEdit={can(membership, "org:write")} action={updateOrgProfile} />
        {consent.ok ? <ConsentSummary consent={consent.data} /> : null}
      </div>
    </>
  );
}

function ConsentSummary({ consent }: { consent: Consent }) {
  const retention = RETENTION.find((r) => r.value === retentionValue(consent.retention_landing_days));
  return (
    <Card>
      <CardHeader>
        <div className="flex flex-wrap items-center gap-2">
          <CardTitle>Data processing</CardTitle>
          <Badge tone={consent.accepted && !consent.needs_review ? "success" : "warning"}>
            {consent.accepted ? (consent.needs_review ? "New version to review" : `Version ${consent.accepted_version} accepted`) : "Not accepted"}
          </Badge>
        </div>
        <CardDescription>The data processing agreement, AI processing and how long originals are kept.</CardDescription>
      </CardHeader>
      <CardContent className="flex flex-wrap items-end justify-between gap-4 text-sm">
        <dl className="grid grid-cols-[auto_1fr] gap-x-4 gap-y-1">
          <dt className="text-muted-foreground">AI processing</dt>
          <dd>{llmTitle(consent.llm_mode)}</dd>
          <dt className="text-muted-foreground">Original files</dt>
          <dd>{retention?.title}</dd>
        </dl>
        <Button asChild variant="outline" size="sm">
          <Link href="/onboarding/consent">{consent.accepted ? "Review" : "Accept the agreement"}</Link>
        </Button>
      </CardContent>
    </Card>
  );
}
