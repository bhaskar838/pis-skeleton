import type { Schemas } from "@dcs/api-client";
import { Card, CardContent, CardDescription, CardHeader, CardTitle, PageHeader } from "@dcs/ui";
import type { Metadata } from "next";
import Link from "next/link";

import { ApiState } from "@/components/api-state";
import { ImportForm } from "@/components/tool-forms";
import { Thresholds, ToolTable } from "@/components/tools";
import { call } from "@/lib/api";
import { thresholds } from "@/lib/tools";

export const metadata: Metadata = { title: "Tool registry" };

// M-09 (Engine bay): every tool in the registry. Staff who may change it import versions by digest (ADR-0085).
export default async function ToolsPage() {
  const [tools, me, config] = await Promise.all([
    call<Schemas["ToolList"]>("/v1/admin/registry/tools"),
    call<Schemas["StaffMeOut"]>("/v1/admin/me"),
    call<Schemas["ConfigOut"]>("/v1/admin/config"),
  ]);
  if (!tools.ok) return <ApiState result={tools} />;
  const canWrite = me.ok && me.data.permissions.includes("platform:tools:write");
  const limits = config.ok ? thresholds(config.data.sections) : [];
  return (
    <>
      <PageHeader
        title="Tool registry"
        description="Tools the engine team ships as signed images. A version is imported by digest, tested in the sandbox against the fixture tenants, and offered to organisations once staff publish it."
      />
      <div className="grid gap-4 lg:grid-cols-[1fr_22rem]">
        <ToolTable tools={tools.data.items} />
        <div className="flex flex-col gap-4">
          {canWrite ? (
            <Card>
              <CardHeader>
                <CardTitle>Import a version</CardTitle>
                <CardDescription>Only an image signed with this environment&apos;s key is imported. Its contract test starts on its own.</CardDescription>
              </CardHeader>
              <CardContent>
                <ImportForm />
              </CardContent>
            </Card>
          ) : null}
          {limits.length ? (
            <Card>
              <CardHeader>
                <CardTitle>Assignment thresholds</CardTitle>
                <CardDescription>What the assessment needs to offer a tool, and to make it primary.</CardDescription>
              </CardHeader>
              <CardContent className="space-y-3">
                <Thresholds settings={limits} />
                <Link href="/engine-bay" className="text-sm text-primary hover:underline">
                  Change them on Engine bay
                </Link>
              </CardContent>
            </Card>
          ) : null}
        </div>
      </div>
    </>
  );
}
