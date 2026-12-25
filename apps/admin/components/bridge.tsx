/**
 * M-06 Bridge fleet (SPEC §9.3; ADR-0169, ADR-0170): the paired computers by state, the list of them, and the agent's
 * releases with how far each is rolled out.
 */
import { Badge, EmptyState, relativeTime, Table, TBody, TD, TH, THead, TR } from "@dcs/ui";
import Link from "next/link";

import { RevokeForm, RolloutForms } from "@/components/bridge-forms";
import {
  type Fleet,
  type FleetAgent,
  type FleetFilter,
  fleetHref,
  isFiltered,
  phaseOf,
  queryOf,
  reads,
  type Release,
  rolloutOf,
  sizeOf,
  standingOf,
  STATE,
  STATES,
  SYSTEM,
} from "@/lib/bridge";

/** Every paired computer by state, each a link to those alone. */
export function FleetStates({ fleet, filter }: { fleet: Fleet; filter: FleetFilter }) {
  return (
    <ul className="grid grid-cols-2 gap-3 lg:grid-cols-4" aria-label="Paired computers by state">
      {STATES.map((state) => {
        const chosen = filter.state === state;
        return (
          <li key={state}>
            <Link
              href={fleetHref({ state: chosen ? "" : state })}
              aria-current={chosen ? "true" : undefined}
              title={STATE[state].hint}
              className={`block rounded-lg border bg-card p-4 hover:bg-accent ${chosen ? "border-primary" : "border-border"}`}
            >
              <span className="text-sm text-muted-foreground">{STATE[state].label}</span>
              <span className="mt-1 block text-2xl font-semibold tabular-nums">{fleet.states[state] ?? 0}</span>
            </Link>
          </li>
        );
      })}
    </ul>
  );
}

function Update({ agent }: { agent: FleetAgent }) {
  const update = agent.update;
  if (!update) return <span className="text-muted-foreground">None offered</span>;
  const { label, tone } = phaseOf(update.phase);
  return (
    <div title={update.at}>
      <Badge tone={tone}>{label}</Badge>
      <p className="mt-1 text-xs text-muted-foreground">
        <span className="font-mono">{update.version}</span>, {relativeTime(update.at)}
      </p>
    </div>
  );
}

export function FleetTable({ fleet, filter, canWrite }: { fleet: Fleet; filter: FleetFilter; canWrite: boolean }) {
  if (!fleet.items.length) {
    return isFiltered(filter) ? (
      <EmptyState title="No computer matches" description="Change the filters to see others." />
    ) : (
      <EmptyState title="No paired computers yet" description="An organisation pairs one from its DCS Bridge page." />
    );
  }
  return (
    <Table aria-label="Paired computers">
      <THead>
        <TR>
          <TH>Organisation</TH>
          <TH>State</TH>
          <TH>Version</TH>
          <TH>Last release offered</TH>
          <TH>System</TH>
          <TH>Reads</TH>
          {canWrite ? <TH>Pairing</TH> : null}
        </TR>
      </THead>
      <TBody>
        {fleet.items.map((a) => {
          const stands = STATE[a.state];
          return (
            <TR key={a.id}>
              <TD>
                <Link href={`/tenants/${a.org_id}`} className="font-medium hover:underline">
                  {a.org_name}
                </Link>
                <p className="font-mono text-xs text-muted-foreground" title="The computer's ID: its owner's name for it is not shown to staff">
                  {a.id}
                </p>
              </TD>
              <TD>
                <Badge tone={stands.tone} title={stands.hint}>
                  {stands.label}
                </Badge>
                <p className="mt-1 text-xs text-muted-foreground" title={a.last_seen_at}>
                  Heard {relativeTime(a.last_seen_at)}
                </p>
              </TD>
              <TD>
                <Link href={fleetHref({ version: a.version })} className="font-mono hover:underline">
                  {a.version}
                </Link>
              </TD>
              <TD>
                <Update agent={a} />
              </TD>
              <TD>
                {a.os_version || SYSTEM[a.os]}
                <p className="text-xs text-muted-foreground">{a.architecture}</p>
              </TD>
              <TD>
                {reads(a.adapters)}
                {a.running_jobs || a.spool_bytes ? (
                  <p className="text-xs text-muted-foreground">
                    {a.running_jobs} running, {sizeOf(a.spool_bytes)} to send
                  </p>
                ) : null}
              </TD>
              {canWrite ? (
                <TD>
                  <RevokeForm agentId={a.id} orgName={a.org_name} back={queryOf(filter)} />
                </TD>
              ) : null}
            </TR>
          );
        })}
      </TBody>
    </Table>
  );
}

/** How many computers run each version, whatever the filters. */
export function FleetVersions({ versions }: { versions: Fleet["versions"] }) {
  if (!versions.length) return <p className="text-sm text-muted-foreground">No paired computers.</p>;
  return (
    <dl className="grid grid-cols-[1fr_max-content] gap-x-4 gap-y-2 text-sm">
      {versions.map((v) => (
        <div key={v.version} className="contents">
          <dt>
            <Link href={fleetHref({ version: v.version })} className="font-mono hover:underline">
              {v.version}
            </Link>
          </dt>
          <dd className="font-medium tabular-nums">{v.agents}</dd>
        </div>
      ))}
    </dl>
  );
}

export function Releases({ releases, canWrite }: { releases: Release[]; canWrite: boolean }) {
  if (!releases.length) {
    return <EmptyState title="No releases yet" description="A release is made and signed with scripts/bridge_release.py, then taken here." />;
  }
  return (
    <ul className="space-y-3" aria-label="Releases">
      {releases.map((r) => {
        const { label, tone } = rolloutOf(r);
        const standing = standingOf(r.standing);
        return (
          <li key={r.version} className="rounded-lg border border-border bg-card p-4">
            <div className="flex flex-wrap items-center gap-2">
              <h3 className="font-mono font-semibold">{r.version}</h3>
              <Badge tone={tone}>{label}</Badge>
              <span className="text-sm text-muted-foreground">
                {r.running} {r.running === 1 ? "computer runs" : "computers run"} it
              </span>
            </div>
            <p className="mt-1 text-xs text-muted-foreground">
              Replaces {r.replaces_from} and newer. Signed with {r.key_id}. Taken by {r.imported_by}{" "}
              <span title={r.imported_at}>{relativeTime(r.imported_at)}</span>.{" "}
              {r.files.map((f) => `${SYSTEM[f.os] ?? f.os} ${f.architecture} ${sizeOf(f.size_bytes)}`).join(", ")}.{" "}
              {r.installers.length
                ? `Installers, on the Bridge page once offered to everyone: ${r.installers.map((i) => i.name).join(", ")}.`
                : "No installers: only computers that have the Bridge get it."}
            </p>
            {standing.length ? (
              <ul className="mt-2 flex flex-wrap gap-2" aria-label={`Computers not on ${r.version} yet`}>
                {standing.map(({ phase, count }) => (
                  <li key={phase}>
                    <Link href={`${fleetHref({ offered: r.version, phase: phase as FleetFilter["phase"] })}#computers`} className="hover:underline">
                      <Badge tone={phaseOf(phase).tone}>
                        {phaseOf(phase).label}: {count}
                      </Badge>
                    </Link>
                  </li>
                ))}
              </ul>
            ) : null}
            {canWrite ? <RolloutForms release={r} /> : null}
          </li>
        );
      })}
    </ul>
  );
}
