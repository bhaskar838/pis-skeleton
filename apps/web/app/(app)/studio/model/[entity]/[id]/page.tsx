import type { CoreRecord } from "@dcs/api-client";
import { Badge, ForbiddenState, formatDateTime, Notice, PageHeader, relativeTime, Table, TBody, TD, TH, THead, TR } from "@dcs/ui";
import type { Metadata } from "next";
import Link from "next/link";
import { notFound } from "next/navigation";

import { ApiState } from "@/components/api-state";
import { call } from "@/lib/api";
import { requireContext } from "@/lib/context";
import { columnLabel, displayValue, ENTITY_NAME, RECORD_ID, recordTitle, shortId } from "@/lib/model";
import { can } from "@/lib/org";

export const metadata: Metadata = { title: "Record" };

function kept(value: unknown): string {
  if (value === null || value === undefined) return "—";
  return typeof value === "object" ? JSON.stringify(value) : String(value);
}

// D-07: one record of the business model: its values, the source records it came from, the source fields kept
// without a place in the model, and its versions.
export default async function RecordPage({ params }: { params: Promise<{ entity: string; id: string }> }) {
  const { membership } = await requireContext();
  if (!can(membership, "studio:read")) return <ForbiddenState />;
  const { entity, id } = await params;
  if (!ENTITY_NAME.test(entity) || !RECORD_ID.test(id)) notFound();
  const result = await call<CoreRecord>(`/v1/core/${entity}/${id}`, { org: membership.org_id, service: "data" });
  if (!result.ok) return <ApiState result={result} returnTo={`/studio/model/${entity}/${id}`} />;
  const r = result.data;
  const info = r.entity;
  const attributes = Object.entries(r.attributes);
  const facts = [
    `loaded ${relativeTime(r.ingested_at)}`,
    r.dq_score === null ? null : `quality ${r.dq_score}`,
    `pipeline ${r.tps_version}`,
  ].filter(Boolean);

  return (
    <>
      <nav aria-label="Breadcrumb" className="mb-2 flex gap-2 text-sm text-muted-foreground">
        <Link href="/studio/model" className="hover:underline">
          Business model
        </Link>
        <span aria-hidden>/</span>
        <Link href={`/studio/model/${info.name}`} className="hover:underline">
          {info.label}
        </Link>
      </nav>
      <PageHeader title={recordTitle(r.id, r.values, info.columns)} description={facts.join(" · ")} />
      {r.is_deleted ? <Notice tone="warning">This record has been deleted in the system it came from.</Notice> : null}

      <section className="mt-6" aria-labelledby="values-heading">
        <h2 id="values-heading" className="mb-3 text-lg font-semibold">
          {info.label} details
        </h2>
        <dl className="grid grid-cols-1 gap-x-8 gap-y-3 sm:grid-cols-2">
          {info.columns.map((c) => {
            const v = displayValue(c, r.values);
            return (
              <div key={c.name} className="min-w-0">
                <dt className="text-xs text-muted-foreground" title={c.description}>
                  {columnLabel(c)}
                  {c.pii !== "none" ? (
                    <Badge tone="neutral" className="ml-2">
                      Personal data
                    </Badge>
                  ) : null}
                </dt>
                <dd className={`truncate ${v.muted ? "text-muted-foreground" : ""}`}>
                  {v.href ? (
                    <Link href={v.href} className="font-mono text-sm hover:underline">
                      {v.text}
                    </Link>
                  ) : (
                    v.text
                  )}
                </dd>
              </div>
            );
          })}
        </dl>
      </section>

      <section className="mt-8" aria-labelledby="sources-heading">
        <h2 id="sources-heading" className="mb-3 text-lg font-semibold">
          Where it came from
        </h2>
        <Table aria-label="Source records">
          <THead>
            <TR>
              <TH>Source</TH>
              <TH>Table</TH>
              <TH>Key in the source</TH>
              <TH>Dataset</TH>
            </TR>
          </THead>
          <TBody>
            {r.source_refs.map((s, i) => (
              <TR key={`${s.source_id}-${s.stream}-${s.source_pk ?? i}`}>
                <TD className="font-mono text-xs">{shortId(s.source_id)}</TD>
                <TD>{s.stream}</TD>
                <TD>{s.source_pk ?? "—"}</TD>
                <TD>
                  {s.dataset_id ? (
                    <Link href={`/studio/datasets/${s.dataset_id}`} className="hover:underline">
                      Open the rows as received
                    </Link>
                  ) : (
                    <span className="text-muted-foreground">No longer registered</span>
                  )}
                </TD>
              </TR>
            ))}
          </TBody>
        </Table>
      </section>

      <section className="mt-8" aria-labelledby="kept-heading">
        <h2 id="kept-heading" className="mb-1 text-lg font-semibold">
          Other fields from the source
        </h2>
        <p className="mb-3 text-sm text-muted-foreground">Kept as received: they have no place in the business model yet.</p>
        {attributes.length === 0 ? (
          <p className="text-sm text-muted-foreground">None.</p>
        ) : (
          <dl className="grid grid-cols-1 gap-x-8 gap-y-3 sm:grid-cols-2">
            {attributes.map(([key, value]) => (
              <div key={key} className="min-w-0">
                <dt className="text-xs text-muted-foreground">{key}</dt>
                <dd className="truncate">{kept(value)}</dd>
              </div>
            ))}
          </dl>
        )}
      </section>

      {r.versions.length > 0 ? (
        <section className="mt-8" aria-labelledby="versions-heading">
          <h2 id="versions-heading" className="mb-3 text-lg font-semibold">
            Versions
          </h2>
          <Table aria-label="Versions">
            <THead>
              <TR>
                <TH>From</TH>
                <TH>Until</TH>
                <TH>Pipeline</TH>
                <TH>Loaded</TH>
              </TR>
            </THead>
            <TBody>
              {r.versions.map((v) => (
                <TR key={v.valid_from}>
                  <TD className="whitespace-nowrap">
                    {formatDateTime(v.valid_from)}
                    {v.is_current ? (
                      <Badge tone="success" className="ml-2">
                        Current
                      </Badge>
                    ) : null}
                  </TD>
                  <TD className="whitespace-nowrap">{v.valid_to ? formatDateTime(v.valid_to) : "—"}</TD>
                  <TD>{v.tps_version}</TD>
                  <TD className="whitespace-nowrap text-muted-foreground">{relativeTime(v.ingested_at)}</TD>
                </TR>
              ))}
            </TBody>
          </Table>
        </section>
      ) : null}
    </>
  );
}
