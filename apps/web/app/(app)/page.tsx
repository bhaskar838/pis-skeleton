import type { Consent, Membership, Org } from "@dcs/api-client";
import { Badge, Button, Card, CardContent, CardDescription, CardHeader, CardTitle, Notice, PageHeader } from "@dcs/ui";
import { Activity, BellRing, Lightbulb, Sparkles } from "lucide-react";
import type { Metadata } from "next";
import Link from "next/link";

import { ProvisioningSteps } from "@/components/shell/live";
import { call } from "@/lib/api";
import { requireContext } from "@/lib/context";
import { t } from "@/lib/i18n";
import { can, regionLabel } from "@/lib/org";

export const metadata: Metadata = { title: "Home" };

// H-01 (Phase 0 shell): workspace status, empty pipeline/toolkit/insights panels with their next action.
export default async function HomePage() {
  const { me, membership } = await requireContext();
  const status = membership.org_status;
  const attention: { text: string; href: string }[] = [];
  if (membership.mfa_required && !me.session_mfa) attention.push({ text: "Confirm two-factor authentication", href: "/auth/mfa" });
  attention.push(...(await setupTasks(membership)));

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

      <div className="grid gap-4 md:grid-cols-2">
        <Panel icon={<Activity className="h-4 w-4" />} title={t("home.health")} empty={t("home.health.empty")} />
        <Card>
          <CardHeader>
            <CardTitle className="flex items-center gap-2">
              <BellRing className="h-4 w-4" aria-hidden /> {t("home.attention")}
            </CardTitle>
          </CardHeader>
          <CardContent>
            {attention.length === 0 ? (
              <p className="text-sm text-muted-foreground">{t("home.attention.empty")}</p>
            ) : (
              <ul className="flex flex-col gap-2">
                {attention.map((a) => (
                  <li key={a.href} className="flex items-center justify-between gap-3 text-sm">
                    <span>{a.text}</span>
                    <Button asChild size="sm" variant="outline">
                      <Link href={a.href}>Open</Link>
                    </Button>
                  </li>
                ))}
              </ul>
            )}
          </CardContent>
        </Card>
        <Panel icon={<Sparkles className="h-4 w-4" />} title={t("home.toolkit")} empty={t("home.toolkit.empty")} />
        <Panel icon={<Lightbulb className="h-4 w-4" />} title={t("home.insights")} empty={t("home.insights.empty")} />
      </div>
    </>
  );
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

function Panel({ icon, title, empty }: { icon: React.ReactNode; title: string; empty: string }) {
  return (
    <Card>
      <CardHeader>
        <CardTitle className="flex items-center gap-2">
          <span aria-hidden>{icon}</span> {title}
        </CardTitle>
      </CardHeader>
      <CardContent>
        <p className="text-sm text-muted-foreground">{empty}</p>
      </CardContent>
    </Card>
  );
}
