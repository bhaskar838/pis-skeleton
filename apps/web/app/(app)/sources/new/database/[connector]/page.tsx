import type { Connector } from "@dcs/api-client";
import { ForbiddenState, PageHeader } from "@dcs/ui";
import type { Metadata } from "next";
import Link from "next/link";
import { notFound, redirect } from "next/navigation";

import { ApiState } from "@/components/api-state";
import { ConnectDatabase } from "@/components/sources/connect-database";
import { call } from "@/lib/api";
import { connectorLabel } from "@/lib/connectors";
import { requireContext } from "@/lib/context";
import { readsInOffice } from "@/lib/databases";
import { can } from "@/lib/org";
import { planItem } from "@/lib/plan";

import {
  checkSource,
  connectDatabase,
  connectPlannedDatabase,
  foundTables,
  lookIntoDatabase,
  makeKeyPair,
  serverCertificate,
  sshHostKey,
  startSignIn,
  syncSource,
  tableColumns,
  updateConnection,
} from "../../../actions";

export const metadata: Metadata = { title: "Connect a database" };

const CONNECTOR = /^[a-z][a-z0-9_]{1,47}$/;

// S-04 (P5-T8a, ADR-0156): where the database is, the snippet that makes DCS's read-only user, the sign-in test, the
// tables to read and a first sync; and how DCS gets there and what it trusts (P5-T8c, ADR-0176). Opened from O-03 (`?plan=<item>`, ADR-0167),
// connecting also ticks that plan item. One in an office is DCS Bridge's to read, where it can (P5-T5b, ADR-0178).
export default async function ConnectDatabasePage({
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
  if (!result.ok) return <ApiState result={result} returnTo={`/sources/new/database/${id}`} />;
  const connector = result.data;
  if (!connector.database) redirect(`/sources/new/api/${id}`); // an app's connector has its own page (S-03)
  const plan = planItem(await searchParams);
  return (
    <>
      <nav aria-label="Breadcrumb" className="mb-2 flex gap-2 text-sm text-muted-foreground">
        <Link href="/sources" className="hover:underline">
          Data sources
        </Link>
        <span aria-hidden>/</span>
        <Link href="/sources/new/database" className="hover:underline">
          Connect a database
        </Link>
      </nav>
      <PageHeader
        title={`Connect ${connectorLabel(connector.connector)}`}
        description={`Let DCS in as a user that can only read, and choose the tables. Connector version ${connector.version}.`}
      />
      {readsInOffice(connector.connector) ? (
        <p className="mb-6 max-w-3xl text-sm text-muted-foreground">
          Is it on a computer in your office, closed to the internet?{" "}
          <Link href={`/sources/bridge${plan ? `?plan=${plan}` : ""}`} className="text-primary underline-offset-4 hover:underline">
            Read it with DCS Bridge
          </Link>{" "}
          instead: nothing is opened to the outside, and its password stays on that computer.
        </p>
      ) : null}
      <ConnectDatabase
        connector={connector}
        connect={plan ? connectPlannedDatabase.bind(null, plan) : connectDatabase}
        check={checkSource}
        save={updateConnection}
        look={lookIntoDatabase}
        found={foundTables}
        columns={tableColumns}
        sync={syncSource}
        certificate={serverCertificate}
        hostKey={sshHostKey}
        newKey={makeKeyPair}
        startSignIn={startSignIn}
      />
    </>
  );
}
