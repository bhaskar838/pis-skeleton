import type { Schemas, TenantDetail } from "@dcs/api-client";
import { Badge, Button, Card, CardContent, CardHeader, CardTitle, EmptyState, formatNumber, Notice, PageHeader, Table, TBody, TD, TH, THead, TR } from "@dcs/ui";
import type { Metadata } from "next";

import { retryProvisioning } from "@/app/actions";
import { ApiState } from "@/components/api-state";
import { call } from "@/lib/api";
import { channelLabel, formatSize, statusTone, utc } from "@/lib/runs";

import { DeprovisionForm } from "./deprovision-form";

export const metadata: Metadata = { title: "Tenant" };

// M-03 (basic): profile, provisioning state, key status (never key material), sources and recent runs (numbers and
// codes only: no source or file names, ADR-0040), recent audit, deprovision.
// Viewing this page is itself audited into the tenant's chain (visible to the customer in G-04).
export default async function TenantPage({ params }: { params: Promise<{ id: string }> }) {
  const { id } = await params;
  const [detail, me] = await Promise.all([
    call<TenantDetail>(`/v1/admin/tenants/${id}`),
    call<Schemas["StaffMeOut"]>("/v1/admin/me"),
  ]);
  if (!detail.ok) return <ApiState result={detail} />;
  const t = detail.data;
  const perms = me.ok ? me.data.permissions : [];
  const canDeprovision = perms.includes("platform:tenants:deprovision") && !["deleted", "deprovisioning"].includes(t.org.status);
  const canRetry = perms.includes("platform:tenants:write") && ["failed", "provisioning"].includes(t.org.status);

  return (
    <>
      <PageHeader
        title={t.org.name}
        description={`${t.org.slug} · ${t.org.tenant_id} · ${t.org.region}`}
        actions={<Badge tone={t.org.status === "active" ? "success" : "warning"}>{t.org.status}</Badge>}
      />
      <Notice>Staff see metadata only. Access to tenant data requires an approved break-glass ticket (coming in a later phase).</Notice>
      <div className="mt-4 grid gap-4 md:grid-cols-3">
        <Card>
          <CardHeader>
            <CardTitle>Database</CardTitle>
          </CardHeader>
          <CardContent className="text-sm">
            {t.db ? (
              <dl className="grid grid-cols-2 gap-1">
                <dt className="text-muted-foreground">Name</dt>
                <dd className="font-mono">{String(t.db.db_name)}</dd>
                <dt className="text-muted-foreground">Status</dt>
                <dd>{String(t.db.status)}</dd>
                <dt className="text-muted-foreground">CBM</dt>
                <dd>{String(t.db.cbm_version ?? "—")}</dd>
              </dl>
            ) : (
              "Not created"
            )}
          </CardContent>
        </Card>
        <Card>
          <CardHeader>
            <CardTitle>Encryption key</CardTitle>
          </CardHeader>
          <CardContent className="text-sm">
            {t.key ? (
              <dl className="grid grid-cols-2 gap-1">
                <dt className="text-muted-foreground">Provider</dt>
                <dd>{String(t.key.provider)}</dd>
                <dt className="text-muted-foreground">Status</dt>
                <dd>{String(t.key.status)}</dd>
                <dt className="text-muted-foreground">Deletion</dt>
                <dd>{t.key.deletion_scheduled_at ? String(t.key.deletion_scheduled_at).slice(0, 10) : "—"}</dd>
              </dl>
            ) : (
              "Not created"
            )}
          </CardContent>
        </Card>
        <Card>
          <CardHeader>
            <CardTitle>People</CardTitle>
          </CardHeader>
          <CardContent className="text-sm">
            <p>{t.member_count} active member(s)</p>
            <p className="mt-1 text-muted-foreground">Owner(s): {t.owners.join(", ") || "—"}</p>
          </CardContent>
        </Card>
      </div>

      {canRetry ? (
        <form action={retryProvisioning} className="mt-4">
          <input type="hidden" name="org_id" value={t.org.id} />
          <Button type="submit" variant="outline">
            Retry provisioning
          </Button>
        </form>
      ) : null}

      <h2 className="mb-2 mt-8 text-sm font-semibold uppercase tracking-wide text-muted-foreground">Sources</h2>
      {t.sources.length === 0 ? (
        <EmptyState title="No sources" />
      ) : (
        <Table aria-label="Sources">
          <THead>
            <TR>
              <TH>Channel</TH>
              <TH>Status</TH>
              <TH className="text-right">Files</TH>
              <TH className="text-right">Runs</TH>
              <TH className="text-right">Rows</TH>
              <TH className="text-right">Problems (7 days)</TH>
              <TH>Last success (UTC)</TH>
              <TH>Latest run</TH>
            </TR>
          </THead>
          <TBody>
            {t.sources.map((s) => (
              <TR key={s.id}>
                <TD>{channelLabel(s.channel)}</TD>
                <TD>
                  <Badge tone={statusTone(s.status)}>{s.status}</Badge>
                </TD>
                <TD className="text-right tabular-nums">{formatNumber(s.files)}</TD>
                <TD className="text-right tabular-nums">{formatNumber(s.runs)}</TD>
                <TD className="text-right tabular-nums">{formatNumber(s.rows)}</TD>
                <TD className={s.problems > 0 ? "text-right tabular-nums text-destructive" : "text-right tabular-nums"}>{formatNumber(s.problems)}</TD>
                <TD className="font-mono text-xs">{utc(s.last_success_at)}</TD>
                <TD>{s.last_run_status ? <Badge tone={statusTone(s.last_run_status)}>{s.last_run_status}</Badge> : "—"}</TD>
              </TR>
            ))}
          </TBody>
        </Table>
      )}

      <h2 className="mb-2 mt-8 text-sm font-semibold uppercase tracking-wide text-muted-foreground">Recent runs</h2>
      {t.recent_runs.length === 0 ? (
        <EmptyState title="No runs yet" />
      ) : (
        <Table aria-label="Recent runs">
          <THead>
            <TR>
              <TH>When (UTC)</TH>
              <TH>Channel</TH>
              <TH>Status</TH>
              <TH>Reason</TH>
              <TH>Format</TH>
              <TH>Parser</TH>
              <TH className="text-right">Size</TH>
              <TH className="text-right">Rows</TH>
              <TH>Trigger</TH>
            </TR>
          </THead>
          <TBody>
            {t.recent_runs.map((r) => (
              <TR key={r.id}>
                <TD className="font-mono text-xs">{utc(r.created_at)}</TD>
                <TD>{channelLabel(r.channel)}</TD>
                <TD>
                  <Badge tone={statusTone(r.status)}>{r.status}</Badge>
                </TD>
                <TD className="font-mono text-xs">{r.reason ?? "—"}</TD>
                <TD className="font-mono text-xs">{r.format ?? "—"}</TD>
                <TD className="font-mono text-xs">{r.parser ?? "—"}</TD>
                <TD className="text-right tabular-nums">{formatSize(r.size)}</TD>
                <TD className="text-right tabular-nums">{r.rows === null ? "—" : formatNumber(r.rows)}</TD>
                <TD className="text-xs">{r.attempt > 1 ? `${r.trigger} · attempt ${r.attempt}` : r.trigger}</TD>
              </TR>
            ))}
          </TBody>
        </Table>
      )}

      <h2 className="mb-2 mt-8 text-sm font-semibold uppercase tracking-wide text-muted-foreground">Recent audit events</h2>
      {t.recent_audit.length === 0 ? (
        <EmptyState title="No events" />
      ) : (
        <Table>
          <THead>
            <TR>
              <TH>When (UTC)</TH>
              <TH>Actor</TH>
              <TH>Action</TH>
            </TR>
          </THead>
          <TBody>
            {t.recent_audit.map((e) => (
              <TR key={e.id}>
                <TD className="font-mono text-xs">{e.ts.replace("T", " ").slice(0, 19)}</TD>
                <TD>{e.actor_type}</TD>
                <TD className="font-mono text-xs">{e.action}</TD>
              </TR>
            ))}
          </TBody>
        </Table>
      )}

      {canDeprovision ? (
        <Card className="mt-8 border-destructive/40">
          <CardHeader>
            <CardTitle className="text-destructive">Deprovision tenant</CardTitle>
          </CardHeader>
          <CardContent>
            <DeprovisionForm orgId={t.org.id} slug={t.org.slug} />
          </CardContent>
        </Card>
      ) : null}
    </>
  );
}
