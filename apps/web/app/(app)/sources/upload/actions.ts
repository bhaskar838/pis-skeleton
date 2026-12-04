"use server";

/**
 * S-05 server actions. The browser asks for an upload ticket here (with the user's session, server-side) and then
 * sends the file straight to the tus endpoint with that single-use ticket; access tokens never reach the browser.
 */
import type { Upload, UploadTicket } from "@dcs/api-client";
import { revalidatePath } from "next/cache";
import { z } from "zod";

import { call } from "@/lib/api";
import { requireContext } from "@/lib/context";
import { problemMessage } from "@/lib/problem";

export type StartResult =
  | { ok: true; upload: Upload; ticket: string; tusUrl: string; maxBytes: number }
  | { ok: false; error: string };

export type ReingestResult = { ok: true } | { ok: false; error: string };

const fileSchema = z.object({
  filename: z.string().trim().min(1, "The file has no name.").max(1024, "The file name is too long."),
  size: z.number().int().min(1, "The file is empty."),
  contentType: z.string().max(255).optional(),
});

export async function startUpload(input: { filename: string; size: number; contentType?: string }): Promise<StartResult> {
  const { membership } = await requireContext();
  const parsed = fileSchema.safeParse(input);
  if (!parsed.success) return { ok: false, error: parsed.error.issues.map((i) => i.message).join("; ") };
  const result = await call<UploadTicket>("/v1/uploads", {
    method: "POST",
    org: membership.org_id,
    body: { filename: parsed.data.filename, size: parsed.data.size, content_type: parsed.data.contentType || null },
  });
  if (!result.ok) return { ok: false, error: problemMessage(result.problem) };
  const { upload, ticket, tus_url, max_bytes } = result.data;
  return { ok: true, upload, ticket, tusUrl: tus_url, maxBytes: max_bytes };
}

/** Process a file recorded as a duplicate anyway (control-api allows this once per upload). */
export async function reingestUpload(uploadId: string): Promise<ReingestResult> {
  const { membership } = await requireContext();
  const id = z.string().uuid().safeParse(uploadId);
  if (!id.success) return { ok: false, error: "Invalid request." };
  const result = await call<Upload>(`/v1/uploads/${id.data}/reingest`, { method: "POST", org: membership.org_id });
  if (!result.ok) return { ok: false, error: problemMessage(result.problem) };
  revalidatePath("/sources/upload");
  return { ok: true };
}
