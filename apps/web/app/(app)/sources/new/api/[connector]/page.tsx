import type { Connector } from "@dcs/api-client";
import { ForbiddenState, PageHeader } from "@dcs/ui";
import type { Metadata } from "next";
import Link from "next/link";
import { notFound, redirect } from "next/navigation";

import { ApiState } from "@/components/api-state";
import { ConnectApiSource } from "@/components/sources/connect-api-source";
import { call } from "@/lib/api";
import { connectorLabel } from "@/lib/connectors";
import { requireContext } from "@/lib/context";
import { can } from "@/lib/org";

import { checkSource, connectApiSource, connectPlannedSource, startSignIn, syncSource, updateConnection } from "../../../actions";

export const metadata: Metadata = { title: "Connect an app" };

const CONNECTOR = /^[a-z][a-z0-9_]{1,47}$/;
const PLAN_ITEM = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

// S-03 (P4-T9a, ADR-0118): the form drawn from the connector's spec, the sign-in test, the streams to read, and a sync
// now; an OAuth connector signs in at its provider's page instead (P4-T5b2, ADR-0122). The schedule arrives with P4-T6a.
// Opened from O-03 (`?plan=<item>`, ADR-0145), connecting also ticks that plan item.
export default async function ConnectPage({
  params,
  searchParams,
}: {
  params: Promise<{ connector: string }>;
  searchParams: Promise<Record<string, string | string[] | undefined>>;
}) {
  const { membership } = await requireContext();
  if (!can(membership, "sources:write")) return <ForbiddenState />;
  const { connector: id } = await params;
  if (!CONNECTOR.test(id)) notFound();
  const result = await call<Connector>(`/v1/connectors/${id}`, { org: membership.org_id });
  if (!result.ok) return <ApiState result={result} returnTo={`/sources/new/api/${id}`} />;
  const connector = result.data;
  if (connector.database) redirect(`/sources/new/database/${id}`); // a database has its own page (S-04)
  const plan = (await searchParams).plan;
  const connect = typeof plan === "string" && PLAN_ITEM.test(plan) ? connectPlannedSource.bind(null, plan) : connectApiSource;
  return (
    <>
      <nav aria-label="Breadcrumb" className="mb-2 flex gap-2 text-sm text-muted-foreground">
        <Link href="/sources" className="hover:underline">
          Data sources
        </Link>
        <span aria-hidden>/</span>
        <Link href="/sources/new/api" className="hover:underline">
          Connect an app
        </Link>
      </nav>
      <PageHeader
        title={`Connect ${connectorLabel(connector.connector)}`}
        description={`Sign in once and choose what to read. Connector version ${connector.version}.`}
      />
      <ConnectApiSource
        connector={connector}
        connect={connect}
        check={checkSource}
        sync={syncSource}
        saveCredential={updateConnection}
        startSignIn={startSignIn}
      />
    </>
  );
}
