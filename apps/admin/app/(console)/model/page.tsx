import type { Schemas } from "@dcs/api-client";
import { PageHeader } from "@dcs/ui";
import type { Metadata } from "next";

import { ApiState } from "@/components/api-state";
import { CbmModel } from "@/components/cbm-model";
import { call } from "@/lib/api";

export const metadata: Metadata = { title: "CBM & templates" };

// M-07 (Fuel lines): the CBM this release carries, the tenant databases' schema versions, the mapping templates and
// what Mapping Memory holds, as counts.
export default async function CbmPage() {
  const overview = await call<Schemas["ModelOverview"]>("/v1/admin/model");
  if (!overview.ok) return <ApiState result={overview} />;
  return (
    <>
      <PageHeader
        title="CBM & templates"
        description="The business model every tenant's data is shaped into, the known exports mapped without the model, and what mapping has learned. No tenant's column names or values."
      />
      <CbmModel data={overview.data} />
    </>
  );
}
