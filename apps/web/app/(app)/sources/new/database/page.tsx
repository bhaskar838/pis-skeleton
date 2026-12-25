import type { Connector } from "@dcs/api-client";
import { Card, CardContent, CardDescription, CardHeader, CardTitle, EmptyState, ForbiddenState, PageHeader } from "@dcs/ui";
import type { Metadata } from "next";
import Link from "next/link";

import { ApiState } from "@/components/api-state";
import { call } from "@/lib/api";
import { connectorLabel } from "@/lib/connectors";
import { requireContext } from "@/lib/context";
import { databaseConnectors, engineLine, isWarehouse, readsInOffice } from "@/lib/databases";
import { can } from "@/lib/org";
import { listText } from "@/lib/sources";

export const metadata: Metadata = { title: "Connect a database" };

// S-04's engine picker (P5-T8a, ADR-0156): the engines this release ships a connector for, and no others. One in an office,
// closed to the internet, is DCS Bridge's to read (P5-T5b, ADR-0178), and so is an Access file or whatever else a driver there
// reads (P5-T5c, ADR-0180).
export default async function DatabasesPage() {
  const { membership } = await requireContext();
  if (!can(membership, "sources:write")) return <ForbiddenState />;
  const result = await call<Connector[]>("/v1/connectors", { org: membership.org_id });
  if (!result.ok) return <ApiState result={result} returnTo="/sources/new/database" />;
  const engines = databaseConnectors(result.data);
  const office = listText(engines.filter((c) => readsInOffice(c.connector)).map((c) => connectorLabel(c.connector)));
  return (
    <>
      <nav aria-label="Breadcrumb" className="mb-2 text-sm">
        <Link href="/sources" className="text-muted-foreground hover:underline">
          Data sources
        </Link>
      </nav>
      <PageHeader
        title="Connect a database"
        description="DCS reads the tables you choose, as a user that can only read, and brings in what changed."
      />
      {engines.length === 0 ? (
        <EmptyState title="No databases to connect yet" description="This release ships no database connector. Upload exports of its tables instead." />
      ) : (
        <ul className="grid gap-4 md:grid-cols-2 lg:grid-cols-3" aria-label="Databases">
          {engines.map((c) => (
            <li key={c.connector}>
              <Link href={`/sources/new/database/${c.connector}`} className="block rounded-lg focus-visible:outline-2 focus-visible:outline-primary">
                <Card className="h-full transition-colors hover:bg-muted">
                  <CardHeader>
                    <CardTitle>{connectorLabel(c.connector)}</CardTitle>
                    <CardDescription>{engineLine(c)}</CardDescription>
                  </CardHeader>
                  <CardContent className="text-sm text-muted-foreground">
                    {isWarehouse(c.connector)
                      ? "Its tables and views, once a day by default: the vendor charges you for what is asked of it."
                      : "Its tables and views, read whole at first and then only what changed."}
                  </CardContent>
                </Card>
              </Link>
            </li>
          ))}
        </ul>
      )}
      {office ? (
        <p className="mt-6 text-sm text-muted-foreground">
          Is it on a computer in your office, closed to the internet?{" "}
          <Link href="/sources/bridge" className="text-primary underline-offset-4 hover:underline">
            DCS Bridge
          </Link>{" "}
          reads {office} there, and opens nothing to the outside.
        </p>
      ) : null}
      <p className="mt-6 text-sm text-muted-foreground">
        Microsoft Access, or another database?{" "}
        <Link href="/sources/bridge" className="text-primary underline-offset-4 hover:underline">
          DCS Bridge
        </Link>{" "}
        reads an Access file on your computer, and any database that computer has an ODBC driver for. Or{" "}
        <Link href="/sources/upload" className="text-primary underline-offset-4 hover:underline">
          upload exports of its tables
        </Link>
        .
      </p>
    </>
  );
}
