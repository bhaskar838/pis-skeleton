/**
 * Asking the DCS team about a dataset's mapping (ADR-0078): the reasons a person picks from, and how a request's
 * status reads. A reason from this list is all that is sent: no free text, so nothing from the data reaches staff.
 */
import type { ConciergeCase } from "@dcs/api-client";

export const HELP_REASONS = {
  wrong_entity: "It maps to the wrong kind of record",
  fields: "Fields are missing or mapped wrongly",
  dry_run: "The dry run fails and I can't see why",
  other: "Something else",
} as const;

export type HelpReason = keyof typeof HELP_REASONS;

export function isHelpReason(value: unknown): value is HelpReason {
  return typeof value === "string" && Object.hasOwn(HELP_REASONS, value);
}

const STATUS_TEXT: Record<string, string> = {
  open: "Waiting for the DCS team",
  in_progress: "The DCS team is on it",
  waiting_tenant: "The DCS team is waiting for you",
  resolved: "Resolved",
  closed: "Closed",
};

export function statusText(status: string): string {
  return STATUS_TEXT[status] ?? status;
}

/** Whether a request is still open: a resolved or closed one is final, and asking again opens a new one. */
export function isOpen(c: Pick<ConciergeCase, "status">): boolean {
  return ["open", "in_progress", "waiting_tenant"].includes(c.status);
}

export function reasonText(reason: string | null | undefined): string {
  return reason && isHelpReason(reason) ? HELP_REASONS[reason] : "—";
}
