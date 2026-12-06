"use server";

/**
 * S-05 server actions. The browser asks for an upload ticket here (with the user's session, server-side) and then
 * sends the file straight to the tus endpoint with that single-use ticket; access tokens never reach the browser.
 * The e-mail-in actions manage the organisation's inbound address (P1-T9a, ADR-0036); the SFTP actions its SFTP
 * drop keys (P1-T9b, ADR-0037).
 */
import type { InboundAddress, SftpAccess, SftpKey, Upload, UploadTicket } from "@dcs/api-client";
import { revalidatePath } from "next/cache";
import { z } from "zod";

import { call } from "@/lib/api";
import { requireContext } from "@/lib/context";
import { problemMessage } from "@/lib/problem";

export type StartResult =
  | { ok: true; upload: Upload; ticket: string; tusUrl: string; maxBytes: number }
  | { ok: false; error: string };

export type ReingestResult = { ok: true } | { ok: false; error: string };

export type InboundResult = { ok: true; address: InboundAddress } | { ok: false; error: string };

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

const PAGE = "/sources/upload";
const MAX_SENDERS = 100;

async function inbound(path: string, method: "POST" | "PUT" | "PATCH", body?: unknown): Promise<InboundResult> {
  const { membership } = await requireContext();
  const result = await call<InboundAddress>(`/v1/inbound-address${path}`, { method, org: membership.org_id, body });
  if (!result.ok) return { ok: false, error: problemMessage(result.problem) };
  revalidatePath(PAGE);
  return { ok: true, address: result.data };
}

/** Create the organisation's e-mail-in address (returns the existing one if it already has one). */
export async function createInboundAddress(): Promise<InboundResult> {
  return inbound("", "POST");
}

/** Replace the address with a new one; the old one stops accepting mail at once. */
export async function rotateInboundAddress(): Promise<InboundResult> {
  return inbound("/rotate", "POST");
}

const sendersSchema = z
  .array(z.string().trim().toLowerCase().min(3).max(254))
  .max(MAX_SENDERS, `At most ${MAX_SENDERS} addresses and domains.`);

/** Mailboxes or @domains accepted besides the members (control-api checks each entry). */
export async function setAllowedSenders(senders: string[]): Promise<InboundResult> {
  const parsed = sendersSchema.safeParse(senders);
  if (!parsed.success) return { ok: false, error: parsed.error.issues.map((i) => i.message).join("; ") };
  return inbound("/allowed-senders", "PUT", { senders: parsed.data });
}

export async function setInboundStatus(status: "active" | "disabled"): Promise<InboundResult> {
  const parsed = z.enum(["active", "disabled"]).safeParse(status);
  if (!parsed.success) return { ok: false, error: "Invalid request." };
  return inbound("", "PATCH", { status: parsed.data });
}

export type SftpResult = { ok: true; access: SftpAccess } | { ok: false; error: string };

/** The connection details and the keys as they are after a change. */
async function sftpAccess(org: string): Promise<SftpResult> {
  const result = await call<SftpAccess>("/v1/sftp", { org });
  if (!result.ok) return { ok: false, error: problemMessage(result.problem) };
  revalidatePath(PAGE);
  return { ok: true, access: result.data };
}

const sftpKeySchema = z.object({
  name: z.string().trim().min(1, "Give the key a name.").max(80, "The name is too long (80 characters at most)."),
  publicKey: z
    .string()
    .trim()
    .min(16, "Paste the whole public key line.")
    .max(16384, "That is too long for a public key.")
    .refine((v) => !/PRIVATE KEY/.test(v), "That is a private key. Paste the public key (the .pub file) instead."),
});

/** Register a public key for the organisation's SFTP login (control-api checks the key type and size). */
export async function addSftpKey(input: { name: string; publicKey: string }): Promise<SftpResult> {
  const { membership } = await requireContext();
  const parsed = sftpKeySchema.safeParse(input);
  if (!parsed.success) return { ok: false, error: parsed.error.issues.map((i) => i.message).join("; ") };
  const result = await call<SftpKey>("/v1/sftp/keys", {
    method: "POST",
    org: membership.org_id,
    body: { name: parsed.data.name, public_key: parsed.data.publicKey },
  });
  if (!result.ok) return { ok: false, error: problemMessage(result.problem) };
  return sftpAccess(membership.org_id);
}

/** Remove a key: it can no longer log in, and a file it is still sending is not accepted. */
export async function revokeSftpKey(keyId: string): Promise<SftpResult> {
  const { membership } = await requireContext();
  const id = z.string().uuid().safeParse(keyId);
  if (!id.success) return { ok: false, error: "Invalid request." };
  const result = await call<null>(`/v1/sftp/keys/${id.data}`, { method: "DELETE", org: membership.org_id });
  if (!result.ok) return { ok: false, error: problemMessage(result.problem) };
  return sftpAccess(membership.org_id);
}
