"use server";

/**
 * S-02's one write (P4-T9c, ADR-0144): ask for a system the catalog does not list. control-api keeps the name as a
 * catalog candidate for the DCS team (M-04's triage), once per organisation however often it asks, and audits the request
 * without it.
 */
import { call } from "@/lib/api";
import { requestName } from "@/lib/catalog";
import { requireContext } from "@/lib/context";
import { problemMessage } from "@/lib/problem";

export type RequestResult = { ok: true } | { ok: false; error: string };

export async function requestConnector(raw: string): Promise<RequestResult> {
  const { membership } = await requireContext();
  const checked = requestName(typeof raw === "string" ? raw : "");
  if (!checked.ok) return checked;
  const result = await call<null>("/v1/catalog/requests", {
    method: "POST",
    org: membership.org_id,
    body: { name: checked.name },
  });
  if (!result.ok) return { ok: false, error: problemMessage(result.problem) };
  return { ok: true };
}
