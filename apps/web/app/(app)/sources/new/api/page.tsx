import type { Connector } from "@dcs/api-client";
import { Card, CardContent, CardDescription, CardHeader, CardTitle, EmptyState, ForbiddenState, PageHeader } from "@dcs/ui";
import type { Metadata } from "next";
import Link from "next/link";

import { ApiState } from "@/components/api-state";
import { call } from "@/lib/api";
import { authLabel, connectorLabel } from "@/lib/connectors";
import { requireContext } from "@/lib/context";
import { appConnectors } from "@/lib/databases";
import { can } from "@/lib/org";

export const metadata: Metadata = { title: "Connect an app" };

// The connectors this release ships (P4-T9a): each opens S-03. Every system DCS knows is S-02's catalog (P4-T9c).
export default async function ConnectorsPage() {
  const { membership } = await requireContext();
  if (!can(membership, "sources:write")) return <ForbiddenState />;
  const result = await call<Connector[]>("/v1/connectors", { org: membership.org_id });
  if (!result.ok) return <ApiState result={result} returnTo="/sources/new/api" />;
  const connectors = appConnectors(result.data); // databases have their own page (S-04)
  return (
    <>
      <nav aria-label="Breadcrumb" className="mb-2 text-sm">
        <Link href="/sources" className="text-muted-foreground hover:underline">
          Data sources
        </Link>
      </nav>
      <PageHeader
        title="Connect an app"
        description="DCS reads your data from the app's API, on its own, after you sign in once."
        actions={
          <Link href="/sources/catalog" className="text-sm text-primary underline-offset-4 hover:underline">
            Not here? Find your system
          </Link>
        }
      />
      {connectors.length === 0 ? (
        <EmptyState title="No apps to connect yet" description="This release ships no connectors. Upload files instead." />
      ) : (
        <ul className="grid gap-4 md:grid-cols-2 lg:grid-cols-3" aria-label="Connectors">
          {connectors.map((c) => (
            <li key={c.connector}>
              <Link href={`/sources/new/api/${c.connector}`} className="block rounded-lg focus-visible:outline-2 focus-visible:outline-primary">
                <Card className="h-full transition-colors hover:bg-muted">
                  <CardHeader>
                    <CardTitle>{connectorLabel(c.connector)}</CardTitle>
                    <CardDescription>
                      {c.auth.map((a) => authLabel(a.type)).join(" or ")} · {c.streams.length}{" "}
                      {c.streams.length === 1 ? "kind of data" : "kinds of data"}
                    </CardDescription>
                  </CardHeader>
                  <CardContent className="text-sm text-muted-foreground">{c.streams.map((s) => s.title).join(", ")}</CardContent>
                </Card>
              </Link>
            </li>
          ))}
        </ul>
      )}
    </>
  );
}
