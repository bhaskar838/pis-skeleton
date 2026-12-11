/**
 * M-11 Model Gateway and LLM usage (SPEC §9 M-11, ADR-0076): the panel's model settings, the route in each region,
 * the prompt versions in use, and what the metered calls cost and how they ended, by task, provider and tenant.
 */
import type { Schemas } from "@dcs/api-client";
import { Badge, Card, CardContent, CardDescription, CardHeader, CardTitle, Table, TBody, TD, TH, THead, TR } from "@dcs/ui";
import Link from "next/link";

import { budgetUse, failed, ms, share, usd, WINDOWS } from "@/lib/llm";

type Overview = Schemas["LlmOverview"];

function Gauge({ label, value, hint }: { label: string; value: string; hint?: string }) {
  return (
    <Card>
      <CardContent className="pt-5">
        <p className="text-xs uppercase tracking-wide text-muted-foreground">{label}</p>
        <p className="mt-1 text-2xl font-semibold tabular-nums">{value}</p>
        {hint ? <p className="text-xs text-muted-foreground">{hint}</p> : null}
      </CardContent>
    </Card>
  );
}

export function LlmUsage({ data }: { data: Overview }) {
  const t = data.totals;
  return (
    <div className="space-y-6">
      <nav aria-label="Window" className="flex gap-1">
        {WINDOWS.map((d) => (
          <Link
            key={d}
            href={d === 30 ? "/llm" : `/llm?days=${d}`}
            aria-current={d === data.days ? "page" : undefined}
            className={`rounded-md px-3 py-1.5 text-sm ${d === data.days ? "bg-accent font-medium" : "text-muted-foreground hover:bg-muted"}`}
          >
            {d} days
          </Link>
        ))}
      </nav>

      <div className="grid gap-4 md:grid-cols-4">
        <Gauge label="Calls" value={String(t.calls)} hint={`last ${data.days} days`} />
        <Gauge label="Cost" value={usd(t.cost_micros)} hint={`${t.tokens_in + t.tokens_out} tokens`} />
        <Gauge label="Did not answer" value={share(failed(t), t.calls)} hint={`${failed(t)} of ${t.calls}`} />
        <Gauge label="Latency" value={ms(t.latency_p50_ms)} hint={`p95 ${ms(t.latency_p95_ms)}`} />
      </div>

      <Card>
        <CardHeader>
          <CardTitle>Settings</CardTitle>
          <CardDescription>
            Changed in <Link href="/fuel-lines" className="underline">Fuel lines</Link>.
          </CardDescription>
        </CardHeader>
        <CardContent>
          <dl className="grid grid-cols-[auto_1fr] gap-x-4 gap-y-1 text-sm">
            <dt className="text-muted-foreground">LLM calls</dt>
            <dd>{data.enabled ? <Badge tone="success">On</Badge> : <Badge tone="danger">Off: templates and rules only</Badge>}</dd>
            <dt className="text-muted-foreground">Mapping model</dt>
            <dd>{data.models.find((m) => m.selected)?.name ?? data.mapping_model}</dd>
            <dt className="text-muted-foreground">Monthly budget per organisation</dt>
            <dd>${data.monthly_budget_usd}</dd>
            <dt className="text-muted-foreground">Answers cached for</dt>
            <dd>{data.cache_days ? `${data.cache_days} days` : "not cached"}</dd>
          </dl>
        </CardContent>
      </Card>

      <section aria-labelledby="routes" className="space-y-2">
        <h2 id="routes" className="text-base font-semibold">
          Routes by region
        </h2>
        <Table aria-label="Routes by region">
          <THead>
            <TR>
              <TH>Region</TH>
              <TH>Status</TH>
              <TH>Model</TH>
              <TH>Input / output per million tokens</TH>
            </TR>
          </THead>
          <TBody>
            {data.routes.map((r) => (
              <TR key={r.region}>
                <TD>
                  {r.region_name} <span className="text-muted-foreground">({r.region})</span>
                </TD>
                <TD>{r.region_status}</TD>
                <TD>{r.model}</TD>
                <TD>
                  {r.problem ? (
                    <span className={r.region_status === "active" ? "text-destructive" : "text-muted-foreground"}>{r.problem}</span>
                  ) : (
                    `$${r.input_per_mtok} / $${r.output_per_mtok}`
                  )}
                </TD>
              </TR>
            ))}
          </TBody>
        </Table>
      </section>

      <section aria-labelledby="tasks" className="space-y-2">
        <h2 id="tasks" className="text-base font-semibold">
          By task and prompt version
        </h2>
        {data.by_task.length === 0 ? (
          <p className="text-sm text-muted-foreground">No calls in this window.</p>
        ) : (
          <Table aria-label="By task and prompt version">
            <THead>
              <TR>
                <TH>Prompt</TH>
                <TH>Calls</TH>
                <TH>Did not answer</TH>
                <TH>Cost</TH>
                <TH>Latency p50 / p95</TH>
                <TH>Last used</TH>
              </TR>
            </THead>
            <TBody>
              {data.by_task.map((r) => (
                <TR key={r.prompt_version}>
                  <TD className="font-mono text-xs">{r.prompt_version}</TD>
                  <TD>{r.calls}</TD>
                  <TD>{failed(r) ? `${failed(r)} (${share(failed(r), r.calls)})` : "0"}</TD>
                  <TD>{usd(r.cost_micros)}</TD>
                  <TD>
                    {ms(r.latency_p50_ms)} / {ms(r.latency_p95_ms)}
                  </TD>
                  <TD>{new Date(r.last_at).toUTCString()}</TD>
                </TR>
              ))}
            </TBody>
          </Table>
        )}
      </section>

      <section aria-labelledby="providers" className="space-y-2">
        <h2 id="providers" className="text-base font-semibold">
          By provider, model and region
        </h2>
        <Table aria-label="By provider, model and region">
          <THead>
            <TR>
              <TH>Provider</TH>
              <TH>Model</TH>
              <TH>Region</TH>
              <TH>Calls</TH>
              <TH>Provider errors</TH>
              <TH>Cost</TH>
            </TR>
          </THead>
          <TBody>
            {data.by_provider.map((r) => (
              <TR key={`${r.provider}/${r.model}/${r.region}`}>
                <TD>{r.provider}</TD>
                <TD>{r.model}</TD>
                <TD>{r.region}</TD>
                <TD>{r.calls}</TD>
                <TD>{r.errors}</TD>
                <TD>{usd(r.cost_micros)}</TD>
              </TR>
            ))}
          </TBody>
        </Table>
      </section>

      <section aria-labelledby="tenants" className="space-y-2">
        <h2 id="tenants" className="text-base font-semibold">
          By tenant
        </h2>
        <Table aria-label="By tenant">
          <THead>
            <TR>
              <TH>Tenant</TH>
              <TH>Region</TH>
              <TH>Calls</TH>
              <TH>Did not answer</TH>
              <TH>Cost in window</TH>
              <TH>This month (of budget)</TH>
            </TR>
          </THead>
          <TBody>
            {data.by_tenant.map((r) => {
              const use = budgetUse(r.month_cost_micros, data.monthly_budget_usd);
              return (
                <TR key={r.org_id}>
                  <TD>
                    <Link href={`/tenants/${r.org_id}`} className="font-medium hover:underline">
                      {r.name}
                    </Link>
                  </TD>
                  <TD>{r.region}</TD>
                  <TD>{r.calls}</TD>
                  <TD>{failed(r)}</TD>
                  <TD>{usd(r.cost_micros)}</TD>
                  <TD>
                    {usd(r.month_cost_micros)} ({use.over ? <Badge tone="danger">{use.text}</Badge> : use.text})
                  </TD>
                </TR>
              );
            })}
          </TBody>
        </Table>
      </section>

      <section aria-labelledby="failures" className="space-y-2">
        <h2 id="failures" className="text-base font-semibold">
          Recent calls that did not answer
        </h2>
        {data.recent_failures.length === 0 ? (
          <p className="text-sm text-muted-foreground">None in this window.</p>
        ) : (
          <Table aria-label="Recent calls that did not answer">
            <THead>
              <TR>
                <TH>When</TH>
                <TH>Tenant</TH>
                <TH>Prompt</TH>
                <TH>Model and region</TH>
                <TH>Attempt</TH>
                <TH>Outcome</TH>
              </TR>
            </THead>
            <TBody>
              {data.recent_failures.map((f) => (
                <TR key={`${f.ts}/${f.org_id}/${f.prompt_version}/${f.attempt}`}>
                  <TD>{new Date(f.ts).toUTCString()}</TD>
                  <TD>
                    <Link href={`/tenants/${f.org_id}`} className="hover:underline">
                      {f.tenant_id ?? f.org_id}
                    </Link>
                  </TD>
                  <TD className="font-mono text-xs">{f.prompt_version}</TD>
                  <TD>
                    {f.model} · {f.region}
                  </TD>
                  <TD>{f.attempt}</TD>
                  <TD>
                    <Badge tone={f.status === "error" ? "danger" : "warning"}>{f.status}</Badge>
                    {f.error ? <span className="ml-2 font-mono text-xs">{f.error}</span> : null}
                  </TD>
                </TR>
              ))}
            </TBody>
          </Table>
        )}
      </section>
    </div>
  );
}
