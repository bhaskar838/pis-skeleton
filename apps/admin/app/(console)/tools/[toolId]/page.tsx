import type { Schemas } from "@dcs/api-client";
import { Card, CardContent, CardDescription, CardHeader, CardTitle, PageHeader } from "@dcs/ui";
import type { Metadata } from "next";
import Link from "next/link";
import { notFound } from "next/navigation";

import { ApiState } from "@/components/api-state";
import { RetireToolForm } from "@/components/tool-forms";
import { Facts, Status, VersionTable, when } from "@/components/tools";
import { call } from "@/lib/api";
import { TOOL_ID } from "@/lib/tools";

export const metadata: Metadata = { title: "Tool" };

// M-09: one tool and its versions, newest first; staff who may change the registry retire the whole tool here.
export default async function ToolPage({ params }: { params: Promise<{ toolId: string }> }) {
  const toolId = decodeURIComponent((await params).toolId);
  if (!TOOL_ID.test(toolId)) notFound();
  const [detail, me] = await Promise.all([
    call<Schemas["ToolDetail"]>(`/v1/admin/registry/tools/${toolId}`),
    call<Schemas["StaffMeOut"]>("/v1/admin/me"),
  ]);
  if (!detail.ok) return <ApiState result={detail} />;
  const t = detail.data;
  const canRetire = me.ok && me.data.permissions.includes("platform:tools:write") && t.status !== "retired";
  return (
    <>
      <nav aria-label="Breadcrumb" className="mb-2 text-sm">
        <Link href="/tools" className="text-muted-foreground hover:underline">
          Tool registry
        </Link>
      </nav>
      <PageHeader title={t.name} description={`${t.id} · ${t.category}${t.kind ? ` · ${t.kind}` : ""}`} />
      <div className="mb-4 flex flex-wrap items-center gap-3 text-sm">
        <Status status={t.status} />
        <span className="text-muted-foreground">
          Published release: <span className="font-mono text-foreground">{t.latest_version ?? "none"}</span>
        </span>
      </div>
      <div className="grid gap-4 lg:grid-cols-[1fr_22rem]">
        <VersionTable toolId={t.id} versions={t.versions} />
        <div className="flex flex-col gap-4">
          <Card>
            <CardHeader>
              <CardTitle>Tool</CardTitle>
            </CardHeader>
            <CardContent>
              <Facts
                rows={[
                  ["Versions", String(t.version_count)],
                  ["Newest", t.newest_version ?? "none"],
                  ["Added", when(t.created_at)],
                  ["Changed", when(t.updated_at)],
                ]}
              />
            </CardContent>
          </Card>
          {canRetire ? (
            <Card>
              <CardHeader>
                <CardTitle>Retire the tool</CardTitle>
                <CardDescription>For a tool that must never run again. Organisations that have it keep its runs and insights.</CardDescription>
              </CardHeader>
              <CardContent>
                <RetireToolForm toolId={t.id} />
              </CardContent>
            </Card>
          ) : null}
        </div>
      </div>
    </>
  );
}
