/**
 * D-09 data readiness report, basic (SPEC §9 D-09, ADR-0070): what data the organisation has, by domain, how far
 * back and how complete, and what to connect next. A server component: the profile is read once per request.
 */
import { Badge, Card, CardContent, CardDescription, CardHeader, CardTitle, formatDateTime, formatNumber, Table, TBody, TD, TH, THead, TR } from "@dcs/ui";

import {
  type DomainRow,
  type Drp,
  historyText,
  percent,
  READINESS_LABEL,
  READINESS_TONE,
  suggestions,
} from "@/lib/readiness";

const REVENUE_LABEL = { subscription: "Subscriptions", transactional: "Transactions", project: "Projects" } as const;

function freshness(hours: number | null): string {
  if (hours === null) return "—";
  if (hours < 48) return `${Math.round(hours)} h ago`;
  return `${Math.round(hours / 24)} days ago`;
}

export function ReadinessReport({ drp, domains }: { drp: Drp; domains: DomainRow[] }) {
  const ready = domains.filter((d) => d.readiness === "READY").length;
  const tips = suggestions(domains);
  const signals = drp.business_signals;
  const withData = domains.filter((d) => d.entities.length > 0);

  return (
    <div className="space-y-6">
      <p className="text-sm text-muted-foreground">
        {ready} of {domains.length} domains ready · profile of {formatDateTime(drp.generated_at)} · pipeline version {drp.tps_version}
      </p>

      <div className="grid gap-4 md:grid-cols-2">
        <Card>
          <CardHeader>
            <CardTitle>What the data says about the business</CardTitle>
            <CardDescription>Read from the business model, not from what you told us at sign-up.</CardDescription>
          </CardHeader>
          <CardContent>
            <dl className="grid grid-cols-[auto_1fr] gap-x-4 gap-y-1 text-sm">
              <dt className="text-muted-foreground">Revenue from</dt>
              <dd>{signals.revenue_model.length ? signals.revenue_model.map((m) => REVENUE_LABEL[m]).join(", ") : "—"}</dd>
              <dt className="text-muted-foreground">Individual customers</dt>
              <dd>{signals.b2c_ratio === null ? "—" : `${percent(signals.b2c_ratio)} of typed customers`}</dd>
              <dt className="text-muted-foreground">Locations</dt>
              <dd>{formatNumber(signals.locations)}</dd>
              <dt className="text-muted-foreground">Currencies</dt>
              <dd>{signals.currencies.length ? signals.currencies.join(", ") : "—"}</dd>
              <dt className="text-muted-foreground">Sales channels</dt>
              <dd>{signals.channels.length ? signals.channels.join(", ") : "—"}</dd>
            </dl>
          </CardContent>
        </Card>
        <Card>
          <CardHeader>
            <CardTitle>To improve readiness</CardTitle>
            <CardDescription>The next sources or fields that would make the most difference.</CardDescription>
          </CardHeader>
          <CardContent>
            {tips.length ? (
              <ul className="list-disc space-y-1 pl-5 text-sm" aria-label="Suggestions">
                {tips.map((t) => (
                  <li key={t.text}>{t.text}</li>
                ))}
              </ul>
            ) : (
              <p className="text-sm">Every domain with data is ready.</p>
            )}
          </CardContent>
        </Card>
      </div>

      <Table aria-label="Readiness by domain">
        <THead>
          <TR>
            <TH>Domain</TH>
            <TH>Readiness</TH>
            <TH>Entities with data</TH>
            <TH>Rows</TH>
            <TH>History</TH>
            <TH>Completeness</TH>
          </TR>
        </THead>
        <TBody>
          {domains.map((d) => (
            <TR key={d.domain}>
              <TD className="font-medium">{d.label}</TD>
              <TD>
                <Badge tone={READINESS_TONE[d.readiness]}>{READINESS_LABEL[d.readiness]}</Badge>
              </TD>
              <TD>
                {d.entities.length} of {d.total}
              </TD>
              <TD>{d.rows ? formatNumber(d.rows) : "—"}</TD>
              <TD>{historyText(d.history)}</TD>
              <TD>{percent(d.completeness)}</TD>
            </TR>
          ))}
        </TBody>
      </Table>

      {withData.length ? (
        <section aria-labelledby="entities-heading" className="space-y-2">
          <h2 id="entities-heading" className="text-base font-semibold">
            Entities with data
          </h2>
          <Table aria-label="Entities with data">
            <THead>
              <TR>
                <TH>Entity</TH>
                <TH>Domain</TH>
                <TH>Rows</TH>
                <TH>History</TH>
                <TH>Needed fields filled</TH>
                <TH>Base-currency amounts</TH>
                <TH>Newest data</TH>
              </TR>
            </THead>
            <TBody>
              {withData.flatMap((d) =>
                d.entities.map((e) => (
                  <TR key={e.name}>
                    <TD className="font-medium">{e.label}</TD>
                    <TD>{d.label}</TD>
                    <TD>{formatNumber(e.profile.rows)}</TD>
                    <TD>{historyText(e.profile.history)}</TD>
                    <TD>{percent(e.completeness)}</TD>
                    <TD>{percent(e.profile.base_amounts)}</TD>
                    <TD>{freshness(e.profile.freshness_hours)}</TD>
                  </TR>
                )),
              )}
            </TBody>
          </Table>
        </section>
      ) : null}
    </div>
  );
}
