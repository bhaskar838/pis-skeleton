/**
 * M-08 concierge queue (SPEC §9 M-08, ADR-0078): the cases DCS staff work on, across tenants (files nobody can read
 * yet, people who asked for help with a mapping), and one case with its facts and history. Tenant metadata only.
 */
import type { Schemas } from "@dcs/api-client";
import { Badge, Card, CardContent, CardHeader, CardTitle, EmptyState, formatDateTime, relativeTime, Table, TBody, TD, TH, THead, TR } from "@dcs/ui";
import Link from "next/link";

import { eventText, factRows, kindLabel, queueHref, STATUS_LABEL, STATUS_TONE, summary, TABS, tabCount } from "@/lib/concierge";

type List = Schemas["CaseList"];
type Detail = Schemas["CaseDetail"];

function Status({ status }: { status: string }) {
  return <Badge tone={STATUS_TONE[status] ?? "neutral"}>{STATUS_LABEL[status] ?? status}</Badge>;
}

export function CaseQueue({ data, tab, kind }: { data: List; tab: string; kind: string | null }) {
  const kinds = Object.entries(data.open_by_kind).sort(([a], [b]) => a.localeCompare(b));
  return (
    <div className="space-y-4">
      <nav aria-label="Status" className="flex flex-wrap gap-1">
        {TABS.map(([t, label]) => (
          <Link
            key={t}
            href={queueHref(t, kind)}
            aria-current={t === tab ? "page" : undefined}
            className={`rounded-md px-3 py-1.5 text-sm ${t === tab ? "bg-accent font-medium" : "text-muted-foreground hover:bg-muted"}`}
          >
            {label} <span className="tabular-nums">{tabCount(data.by_status, t)}</span>
          </Link>
        ))}
      </nav>
      {kinds.length ? (
        <nav aria-label="Kind" className="flex flex-wrap gap-2 text-sm">
          <Link href={queueHref(tab)} aria-current={kind ? undefined : "page"} className={kind ? "text-muted-foreground hover:underline" : "font-medium"}>
            Every kind
          </Link>
          {kinds.map(([k, n]) => (
            <Link key={k} href={queueHref(tab, k)} aria-current={k === kind ? "page" : undefined} className={k === kind ? "font-medium" : "text-muted-foreground hover:underline"}>
              {kindLabel(k)} ({n} open)
            </Link>
          ))}
        </nav>
      ) : null}
      {data.items.length ? (
        <Table aria-label="Concierge cases">
          <THead>
            <TR>
              <TH>Case</TH>
              <TH>Tenant</TH>
              <TH>Status</TH>
              <TH>Assignee</TH>
              <TH>Opened</TH>
            </TR>
          </THead>
          <TBody>
            {data.items.map((c) => (
              <TR key={c.id}>
                <TD>
                  <Link href={`/concierge/${c.id}`} className="font-medium hover:underline">
                    {kindLabel(c.kind)}
                  </Link>
                  <p className="text-xs text-muted-foreground">{summary(c)}</p>
                </TD>
                <TD>
                  <Link href={`/tenants/${c.org_id}`} className="hover:underline">
                    {c.org_name}
                  </Link>
                  <p className="font-mono text-xs text-muted-foreground">{c.tenant_id}</p>
                </TD>
                <TD>
                  <Status status={c.status} />
                </TD>
                <TD>{c.assignee ?? <span className="text-muted-foreground">nobody</span>}</TD>
                <TD title={c.created_at}>{relativeTime(c.created_at)}</TD>
              </TR>
            ))}
          </TBody>
        </Table>
      ) : (
        <EmptyState title="No cases here" description="Nothing waits for DCS staff in this view." />
      )}
      {data.next_cursor ? (
        <Link href={queueHref(tab, kind, data.next_cursor)} className="text-sm hover:underline">
          Older cases →
        </Link>
      ) : null}
    </div>
  );
}

export function CaseFacts({ data }: { data: Detail }) {
  return (
    <div className="grid gap-4 md:grid-cols-2">
      <Card>
        <CardHeader>
          <CardTitle>Case</CardTitle>
        </CardHeader>
        <CardContent>
          <dl className="grid grid-cols-[auto_1fr] gap-x-4 gap-y-1 text-sm">
            <dt className="text-muted-foreground">Tenant</dt>
            <dd>
              <Link href={`/tenants/${data.org_id}`} className="hover:underline">
                {data.org_name}
              </Link>{" "}
              <span className="font-mono text-xs text-muted-foreground">{data.tenant_id}</span>
            </dd>
            <dt className="text-muted-foreground">Status</dt>
            <dd>
              <Status status={data.status} />
            </dd>
            <dt className="text-muted-foreground">Assignee</dt>
            <dd>{data.assignee ?? "nobody"}</dd>
            <dt className="text-muted-foreground">Opened</dt>
            <dd>{formatDateTime(data.created_at)}</dd>
            {data.resolved_at ? (
              <>
                <dt className="text-muted-foreground">Closed</dt>
                <dd>{formatDateTime(data.resolved_at)}</dd>
              </>
            ) : null}
          </dl>
        </CardContent>
      </Card>
      <Card>
        <CardHeader>
          <CardTitle>{kindLabel(data.kind)}</CardTitle>
        </CardHeader>
        <CardContent>
          <dl className="grid grid-cols-[auto_1fr] gap-x-4 gap-y-1 text-sm">
            {factRows(data.kind, data.payload).map(([label, value]) => (
              <div key={label} className="contents">
                <dt className="text-muted-foreground">{label}</dt>
                <dd className="break-all">{value}</dd>
              </div>
            ))}
          </dl>
        </CardContent>
      </Card>
    </div>
  );
}

export function CaseHistory({ data }: { data: Detail }) {
  if (!data.history.length) return <p className="text-sm text-muted-foreground">No recorded events about this case.</p>;
  return (
    <ol aria-label="History" className="space-y-1 text-sm">
      {data.history.map((e, i) => (
        <li key={`${e.ts}-${i}`}>
          <span className="text-muted-foreground">{formatDateTime(e.ts)}</span> · {eventText(e)}{" "}
          <span className="text-muted-foreground">
            by {e.actor_type === "staff" ? (e.actor_id ?? "DCS staff") : e.actor_type === "user" ? "the customer" : e.actor_type}
          </span>
        </li>
      ))}
    </ol>
  );
}
