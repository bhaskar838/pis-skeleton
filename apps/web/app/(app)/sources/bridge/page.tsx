import type { BridgeAgent, BridgeInstallers } from "@dcs/api-client";
import { ForbiddenState, PageHeader } from "@dcs/ui";
import type { Metadata } from "next";
import Link from "next/link";

import { ApiState } from "@/components/api-state";
import { LiveRefresh } from "@/components/shell/live";
import { PairComputer, PairedComputers } from "@/components/sources/bridge-computers";
import { call } from "@/lib/api";
import { requireContext } from "@/lib/context";
import { can } from "@/lib/org";
import { planItem } from "@/lib/plan";

import { connectOnComputer, connectPlannedOnComputer, createPairingCode, listCompanies, revokeAgent } from "../actions";

export const metadata: Metadata = { title: "DCS Bridge" };

// S-07 (P5-T8b, ADR-0164): the computers paired with DCS, pairing another, and the Tally companies open on one and its
// folders (P5-T5d, ADR-0168) and databases (P5-T5b, ADR-0178; Access and ODBC: P5-T5c, ADR-0180) made sources. It says
// first who needs it: a business whose apps all run in a browser never does. The installers are those of the newest
// release (P5-T6a, ADR-0181); without one, or when they cannot be read, the page says who has them. Opened from O-03
// (`?plan=<item>`, ADR-0167), what is connected also ticks that plan item.
export default async function BridgePage({
  searchParams,
}: {
  searchParams: Promise<Record<string, string | string[] | undefined>>;
}) {
  const { membership } = await requireContext();
  if (!can(membership, "sources:read")) return <ForbiddenState />;
  const agents = await call<BridgeAgent[]>("/v1/bridge/agents", { org: membership.org_id });
  if (!agents.ok) return <ApiState result={agents} returnTo="/sources/bridge" />;
  const canWrite = can(membership, "sources:write");
  const installers = canWrite ? await call<BridgeInstallers>("/v1/bridge/installers", { org: membership.org_id }) : null;
  const plan = planItem(await searchParams);
  return (
    <>
      <nav aria-label="Breadcrumb" className="mb-2 text-sm">
        <Link href="/sources" className="text-muted-foreground hover:underline">
          Data sources
        </Link>
      </nav>
      <PageHeader
        title="DCS Bridge"
        description="For data that lives on a computer in your office: Tally, an Access file or another database, or a folder your software saves reports in."
      />
      {/* by the clock too: what an owner allows on a computer, pauses or switches off comes with no event */}
      <LiveRefresh
        orgId={membership.org_id}
        events={["bridge.agent", "source.status"]}
        everySeconds={5}
        realtimeUrl={process.env.NEXT_PUBLIC_REALTIME_URL}
      />
      <div className="flex max-w-3xl flex-col gap-6">
        <p className="text-sm text-muted-foreground">
          You need this only if some of your data lives on your own computer. Apps you open in a browser connect without
          installing anything:{" "}
          <Link href="/sources/catalog" className="text-primary underline-offset-4 hover:underline">
            find your system
          </Link>
          . And{" "}
          <Link href="/sources/upload" className="text-primary underline-offset-4 hover:underline">
            uploading exports
          </Link>{" "}
          always works.
        </p>
        <PairedComputers
          agents={agents.data}
          canWrite={canWrite}
          companies={listCompanies}
          connect={plan ? connectPlannedOnComputer.bind(null, plan) : connectOnComputer}
          revoke={revokeAgent}
        />
        {canWrite ? (
          <PairComputer
            create={createPairingCode}
            installers={installers?.ok ? installers.data : undefined}
            computers={agents.data.map((a) => a.id)}
          />
        ) : null}
      </div>
    </>
  );
}
