import type { Schemas } from "@dcs/api-client";
import { PageHeader } from "@dcs/ui";
import type { Metadata } from "next";

import { ApiState } from "@/components/api-state";
import { LlmUsage } from "@/components/llm-usage";
import { call } from "@/lib/api";
import { windowOf } from "@/lib/llm";

export const metadata: Metadata = { title: "Model gateway" };

// M-11 (Fuel lines): the gateway's settings, routes, prompt versions, and the metered calls' cost and errors.
export default async function ModelGatewayPage({ searchParams }: { searchParams: Promise<{ days?: string }> }) {
  const days = windowOf((await searchParams).days);
  const overview = await call<Schemas["LlmOverview"]>(`/v1/admin/llm?days=${days}`);
  if (!overview.ok) return <ApiState result={overview} />;
  return (
    <>
      <PageHeader
        title="Model gateway"
        description="Which model maps data in each region, and what its calls cost and how they ended. Never any prompt or answer text."
      />
      <LlmUsage data={overview.data} />
    </>
  );
}
