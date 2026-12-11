/**
 * M-07 CBM and mapping templates (SPEC §9 M-07, ADR-0077): the business model this release carries, which version
 * each tenant database is on, the entities with their fields, the mapping templates, and what Mapping Memory holds,
 * as counts (never an organisation's column names).
 */
import type { Schemas } from "@dcs/api-client";
import { Badge, Card, CardContent, CardDescription, CardHeader, CardTitle, Table, TBody, TD, TH, THead, TR } from "@dcs/ui";
import Link from "next/link";

type Overview = Schemas["ModelOverview"];
type Entity = Schemas["EntityOut"];

function Fact({ label, value }: { label: string; value: string }) {
  return (
    <Card>
      <CardContent className="pt-5">
        <p className="text-xs uppercase tracking-wide text-muted-foreground">{label}</p>
        <p className="mt-1 text-2xl font-semibold tabular-nums">{value}</p>
      </CardContent>
    </Card>
  );
}

/** Entities in the dictionary's order, grouped by domain in the order domains first appear. */
export function byDomain(entities: Overview["entities"]): [string, Overview["entities"]][] {
  const groups = new Map<string, Overview["entities"]>();
  for (const e of entities) groups.set(e.domain, [...(groups.get(e.domain) ?? []), e]);
  return [...groups.entries()];
}

export function CbmModel({ data }: { data: Overview }) {
  const memory = data.memory;
  const behind = data.tenants_by_version.filter((v) => v.cbm_version !== data.schema_version).reduce((n, v) => n + v.tenants, 0);
  return (
    <div className="space-y-6">
      <div className="grid gap-4 md:grid-cols-4">
        <Fact label="CBM" value={`v${data.model_version}`} />
        <Fact label="Tenant schema" value={`${data.schema_version} (rev. ${data.schema_revision})`} />
        <Fact label="Entities" value={String(data.entities.length)} />
        <Fact label="Templates" value={String(data.templates.length)} />
      </div>

      <div className="grid gap-4 md:grid-cols-2">
        <Card>
          <CardHeader>
            <CardTitle>Tenant databases by schema version</CardTitle>
            <CardDescription>
              {behind ? `${behind} not yet on ${data.schema_version}: the rollout migrates them.` : `All on ${data.schema_version}.`}
            </CardDescription>
          </CardHeader>
          <CardContent>
            <Table aria-label="Tenant databases by schema version">
              <THead>
                <TR>
                  <TH>Version</TH>
                  <TH>Tenants</TH>
                </TR>
              </THead>
              <TBody>
                {data.tenants_by_version.map((v) => (
                  <TR key={v.cbm_version ?? "none"}>
                    <TD>{v.cbm_version ?? "not recorded"}</TD>
                    <TD>{v.tenants}</TD>
                  </TR>
                ))}
              </TBody>
            </Table>
          </CardContent>
        </Card>
        <Card>
          <CardHeader>
            <CardTitle>Mapping Memory</CardTitle>
            <CardDescription>Fields people accepted, kept as metadata. Counted here, never shown.</CardDescription>
          </CardHeader>
          <CardContent>
            <dl className="grid grid-cols-[auto_1fr] gap-x-4 gap-y-1 text-sm">
              <dt className="text-muted-foreground">Remembered fields</dt>
              <dd>{memory.fields}</dd>
              <dt className="text-muted-foreground">Organisations</dt>
              <dd>{memory.organisations}</dd>
              <dt className="text-muted-foreground">Accepted versions</dt>
              <dd>{memory.versions}</dd>
              <dt className="text-muted-foreground">Shared with others</dt>
              <dd>
                {memory.shared_min_orgs
                  ? `${memory.shared_fields} fields that at least ${memory.shared_min_orgs} organisations agree on`
                  : "off: each organisation learns from its own"}
              </dd>
              <dt className="text-muted-foreground">Embedding model</dt>
              <dd>{memory.models.length ? memory.models.join(", ") : "—"}</dd>
            </dl>
          </CardContent>
        </Card>
      </div>

      {memory.top_fields.length ? (
        <section aria-labelledby="agreed" className="space-y-2">
          <h2 id="agreed" className="text-base font-semibold">
            Most agreed fields
          </h2>
          <Table aria-label="Most agreed fields">
            <THead>
              <TR>
                <TH>Field</TH>
                <TH>Organisations</TH>
                <TH>Remembered</TH>
              </TR>
            </THead>
            <TBody>
              {memory.top_fields.map((f) => (
                <TR key={`${f.entity}.${f.field}`}>
                  <TD className="font-mono text-xs">
                    {f.entity}.{f.field}
                  </TD>
                  <TD>
                    {f.organisations}
                    {memory.shared_min_orgs && f.organisations >= memory.shared_min_orgs ? (
                      <Badge tone="success" className="ml-2">
                        shared
                      </Badge>
                    ) : null}
                  </TD>
                  <TD>{f.rows}</TD>
                </TR>
              ))}
            </TBody>
          </Table>
        </section>
      ) : null}

      <section aria-labelledby="templates" className="space-y-2">
        <h2 id="templates" className="text-base font-semibold">
          Mapping templates
        </h2>
        <p className="text-sm text-muted-foreground">Known exports mapped without the model. A released template never changes: a new mapping is a new version.</p>
        <Table aria-label="Mapping templates">
          <THead>
            <TR>
              <TH>Template</TH>
              <TH>Each row is</TH>
              <TH>Also fills</TH>
              <TH>Roles (required)</TH>
              <TH>Only for</TH>
            </TR>
          </THead>
          <TBody>
            {data.templates.map((t) => (
              <TR key={`${t.name}@${t.version}`}>
                <TD>
                  <span className="font-medium">{t.name}</span> <span className="text-muted-foreground">v{t.version}</span>
                  <p className="text-xs text-muted-foreground">{t.description}</p>
                </TD>
                <TD>
                  <Link href={`/model/${t.target}`} className="hover:underline">
                    {t.target}
                  </Link>
                </TD>
                <TD>{t.children.length ? t.children.join(", ") : "—"}</TD>
                <TD>
                  {t.roles} ({t.required_roles.join(", ") || "none"})
                </TD>
                <TD>{t.parser ? `${t.parser}${t.stream ? ` · ${t.stream}` : ""}` : "any source"}</TD>
              </TR>
            ))}
          </TBody>
        </Table>
      </section>

      <section aria-labelledby="entities" className="space-y-2">
        <h2 id="entities" className="text-base font-semibold">
          Entities and the field dictionary
        </h2>
        <Table aria-label="Entities">
          <THead>
            <TR>
              <TH>Entity</TH>
              <TH>Domain</TH>
              <TH>Kind</TH>
              <TH>Fields</TH>
              <TH>Commonly needed</TH>
              <TH>Personal data</TH>
            </TR>
          </THead>
          <TBody>
            {byDomain(data.entities).flatMap(([, entities]) =>
              entities.map((e) => (
                <TR key={e.name}>
                  <TD>
                    <Link href={`/model/${e.name}`} className="font-medium hover:underline">
                      {e.label}
                    </Link>{" "}
                    <span className="font-mono text-xs text-muted-foreground">{e.name}</span>
                  </TD>
                  <TD>{e.domain}</TD>
                  <TD>{e.kind}</TD>
                  <TD>{e.fields}</TD>
                  <TD>{e.needed}</TD>
                  <TD>
                    {e.pii}
                    {e.sensitive ? ` + ${e.sensitive} encrypted` : ""}
                  </TD>
                </TR>
              )),
            )}
          </TBody>
        </Table>
      </section>

      <details className="text-sm">
        <summary className="cursor-pointer text-muted-foreground">Schema revisions</summary>
        <ul className="mt-2 grid grid-cols-2 gap-1 md:grid-cols-4">
          {data.revisions.map((r) => (
            <li key={r.revision} className="font-mono text-xs">
              {r.revision} → {r.cbm_version}
            </li>
          ))}
        </ul>
      </details>
    </div>
  );
}

const PII_TONE = { none: "neutral", pii: "warning", sensitive_pii: "danger" } as const;

export function EntityFields({ entity }: { entity: Entity }) {
  return (
    <div className="space-y-4">
      <p className="text-sm">{entity.description}</p>
      {entity.synonyms.length ? <p className="text-xs text-muted-foreground">Also called: {entity.synonyms.join(", ")}</p> : null}
      <Table aria-label="Fields">
        <THead>
          <TR>
            <TH>Field</TH>
            <TH>Type</TH>
            <TH>Description</TH>
            <TH>Flags</TH>
          </TR>
        </THead>
        <TBody>
          {[...entity.fields, ...entity.common_fields].map((f) => (
            <TR key={f.name}>
              <TD className="font-mono text-xs">{f.name}</TD>
              <TD>
                {f.type}
                {f.ref ? (
                  <>
                    {" → "}
                    <Link href={`/model/${f.ref}`} className="hover:underline">
                      {f.ref}
                    </Link>
                  </>
                ) : null}
              </TD>
              <TD>
                {f.description}
                {f.values?.length ? <p className="text-xs text-muted-foreground">{f.values.join(", ")}</p> : null}
              </TD>
              <TD className="space-x-1">
                {f.required ? <Badge tone="neutral">required</Badge> : null}
                {f.needed ? <Badge tone="success">needed</Badge> : null}
                {f.pii !== "none" ? <Badge tone={PII_TONE[f.pii as keyof typeof PII_TONE] ?? "warning"}>{f.pii.replace("_", " ")}</Badge> : null}
              </TD>
            </TR>
          ))}
        </TBody>
      </Table>
    </div>
  );
}
