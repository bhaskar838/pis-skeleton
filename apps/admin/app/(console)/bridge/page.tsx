import type { Schemas } from "@dcs/api-client";
import { Button, Card, CardContent, CardDescription, CardHeader, CardTitle, Input, Notice, PageHeader } from "@dcs/ui";
import type { Metadata } from "next";
import Link from "next/link";

import { ApiState } from "@/components/api-state";
import { FleetStates, FleetTable, FleetVersions, Releases } from "@/components/bridge";
import { ImportReleaseForm } from "@/components/bridge-forms";
import { call } from "@/lib/api";
import { filterFrom, fleetHref, isFiltered, PHASE, PHASES, queryOf, STATE, STATES } from "@/lib/bridge";

export const metadata: Metadata = { title: "Bridge agents" };

const SELECT = "h-9 rounded-md border border-border bg-background px-2 text-sm";

// M-06 (Wheels): every organisation's paired computers, and the agent's releases with their staged rollout
// (ADR-0169, ADR-0170). A computer is an ID here: its owner's names for it and for what it reads stay with them.
export default async function BridgePage({ searchParams }: { searchParams: Promise<Record<string, string | string[] | undefined>> }) {
  const params = await searchParams;
  const filter = filterFrom(params);
  const query = queryOf(filter);
  const [fleet, releases, me] = await Promise.all([
    call<Schemas["FleetOut"]>(`/v1/admin/bridge/agents${query ? `?${query}` : ""}`),
    call<Schemas["ReleaseList"]>("/v1/admin/bridge/releases"),
    call<Schemas["StaffMeOut"]>("/v1/admin/me"),
  ]);
  if (!fleet.ok) return <ApiState result={fleet} />;
  if (!releases.ok) return <ApiState result={releases} />;
  const canWrite = me.ok && me.data.permissions.includes("platform:bridge:write");
  const next = fleet.data.next_cursor;
  return (
    <>
      <PageHeader
        title="Bridge agents"
        description="The computers organisations have paired with DCS, and the Bridge Agent's releases. A release reaches computers in steps: raise its percentage once those that have it are well."
      />
      {params.done === "revoked" ? (
        <div className="mb-4">
          <Notice tone="success">The pairing has ended. Its organisation is told, and it is in their audit log.</Notice>
        </div>
      ) : null}
      <FleetStates fleet={fleet.data} filter={filter} />

      <section aria-labelledby="releases" className="mt-8">
        <h2 id="releases" className="mb-3 text-lg font-semibold">
          Releases
        </h2>
        <div className="grid items-start gap-4 lg:grid-cols-[1fr_20rem]">
          <Releases releases={releases.data.releases} canWrite={canWrite} />
          <div className="flex flex-col gap-4">
            {canWrite ? (
              <Card>
                <CardHeader>
                  <CardTitle>Take a release</CardTitle>
                  <CardDescription>Only one signed with a key of this deployment is taken. It is offered to no one until you raise its percentage.</CardDescription>
                </CardHeader>
                <CardContent>
                  <ImportReleaseForm />
                </CardContent>
              </Card>
            ) : null}
            <Card>
              <CardHeader>
                <CardTitle>Versions in use</CardTitle>
              </CardHeader>
              <CardContent>
                <FleetVersions versions={fleet.data.versions} />
              </CardContent>
            </Card>
          </div>
        </div>
      </section>

      <section aria-labelledby="computers" className="mt-8">
        <h2 id="computers" className="mb-3 text-lg font-semibold">
          Paired computers
        </h2>
        <form method="get" className="mb-4 flex flex-wrap items-end gap-2" role="search" aria-label="Filter the computers">
          <label className="flex flex-col gap-1 text-sm">
            <span className="text-muted-foreground">Organisation</span>
            <Input name="q" defaultValue={filter.q} maxLength={80} className="w-56" />
          </label>
          <label className="flex flex-col gap-1 text-sm">
            <span className="text-muted-foreground">State</span>
            <select name="state" defaultValue={filter.state} className={SELECT}>
              <option value="">Any</option>
              {STATES.map((s) => (
                <option key={s} value={s}>
                  {STATE[s].label}
                </option>
              ))}
            </select>
          </label>
          <label className="flex flex-col gap-1 text-sm">
            <span className="text-muted-foreground">Version</span>
            <Input name="version" defaultValue={filter.version} maxLength={64} className="w-28 font-mono" />
          </label>
          <label className="flex flex-col gap-1 text-sm">
            <span className="text-muted-foreground">Release offered</span>
            <Input name="offered" defaultValue={filter.offered} maxLength={64} className="w-28 font-mono" />
          </label>
          <label className="flex flex-col gap-1 text-sm">
            <span className="text-muted-foreground">Stands with it</span>
            <select name="phase" defaultValue={filter.phase} className={SELECT}>
              <option value="">Any way</option>
              {PHASES.map((p) => (
                <option key={p} value={p}>
                  {PHASE[p].label}
                </option>
              ))}
            </select>
          </label>
          <Button type="submit" variant="outline">
            Filter
          </Button>
          {isFiltered(filter) ? (
            <Link href={fleetHref({})} className="px-2 py-2 text-sm text-primary hover:underline">
              Clear
            </Link>
          ) : null}
        </form>
        <FleetTable fleet={fleet.data} filter={filter} canWrite={canWrite} />
        <nav aria-label="Pages" className="mt-3 flex gap-4 text-sm">
          {filter.cursor ? (
            <Link href={fleetHref({ ...filter, cursor: "" })} className="text-primary hover:underline">
              First page
            </Link>
          ) : null}
          {next ? (
            <Link href={fleetHref({ ...filter, cursor: next })} className="text-primary hover:underline">
              Next page
            </Link>
          ) : null}
        </nav>
      </section>
    </>
  );
}
