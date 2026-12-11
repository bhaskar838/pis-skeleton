import type { Schemas } from "@dcs/api-client";
import { PageHeader } from "@dcs/ui";
import type { Metadata } from "next";
import Link from "next/link";
import { notFound } from "next/navigation";

import { ApiState } from "@/components/api-state";
import { EntityFields } from "@/components/cbm-model";
import { call } from "@/lib/api";

export const metadata: Metadata = { title: "CBM entity" };

const NAME = /^[a-z][a-z0-9_]{0,62}$/;

// M-07: one CBM entity's fields, as the field dictionary describes them.
export default async function EntityPage({ params }: { params: Promise<{ entity: string }> }) {
  const { entity } = await params;
  if (!NAME.test(entity)) notFound();
  const result = await call<Schemas["EntityOut"]>(`/v1/admin/model/entities/${entity}`);
  if (!result.ok) return <ApiState result={result} />;
  const e = result.data;
  return (
    <>
      <PageHeader title={e.label} description={`${e.domain} · ${e.kind} · ${e.name}`} />
      <p className="mb-4 text-sm">
        <Link href="/model" className="text-muted-foreground hover:underline">
          ← CBM & templates
        </Link>
      </p>
      <EntityFields entity={e} />
    </>
  );
}
