/**
 * Deciding about action proposals (P3-T8c1, ADR-0106): who may do what, and the decisions in words. The API decides
 * every one (control-api `POST /v1/proposals/{id}/decisions`, the tool runner's rules); these only say which controls
 * a person is offered. Nothing is ever executed.
 */
import type { ProposalDecision, RunActionProposal } from "@dcs/api-client";

export const BASIC = "actions:approve_basic";
export const ELEVATED = "actions:approve_elevated";
export const COMMENT_MAX = 2000;

export interface Deciding {
  basic: boolean;
  elevated: boolean;
  /** The person's user ID: their own decisions say "You". */
  me: string;
  /** Members' names by user ID, for people who may read the team; else empty. */
  names: Record<string, string>;
}

/** Approving or rejecting: level 0-1 needs the basic permission, 2 and above the elevated one. */
export function mayDecide(level: number, d: Pick<Deciding, "basic" | "elevated">): boolean {
  return level >= 2 ? d.elevated : d.basic || d.elevated;
}

export function mayComment(d: Pick<Deciding, "basic" | "elevated">): boolean {
  return d.basic || d.elevated;
}

/** "1 of 2 approvals" while a level-4 proposal waits for its second person; nothing otherwise. */
export function approvalText(p: Pick<RunActionProposal, "approvals" | "approvals_needed" | "status">): string | null {
  if (p.approvals_needed <= 1 || p.status !== "open") return null;
  return `${p.approvals} of ${p.approvals_needed} approvals`;
}

export function approvedByMe(p: Pick<RunActionProposal, "decisions">, me: string): boolean {
  return p.decisions.some((d) => d.decision === "approve" && d.decided_by === me);
}

export function personName(id: string, d: Pick<Deciding, "me" | "names">): string {
  if (id === d.me) return "You";
  return d.names[id] ?? "A colleague";
}

const VERBS: Record<string, string> = { approve: "Approved", reject: "Rejected", comment: "Comment" };

/** "Approved by You", "Rejected by Asha", "Comment by A colleague". */
export function decisionLine(decision: ProposalDecision, d: Pick<Deciding, "me" | "names">): string {
  return `${VERBS[decision.decision] ?? "Decided"} by ${personName(decision.decided_by, d)}`;
}

/** What a person can do with a proposal now, for the controls offered. */
export function offers(p: Pick<RunActionProposal, "governance_level" | "status" | "decisions">, d: Deciding) {
  const decide = p.status === "open" && mayDecide(p.governance_level, d);
  const secondNeeded = p.governance_level >= 4 && approvedByMe(p, d.me);
  return { approve: decide && !secondNeeded, reject: decide, comment: mayComment(d), secondNeeded };
}

/** Names by user ID from the team list (`GET /v1/orgs/{id}/members`), name else e-mail. */
export function namesOf(members: { user_id: string; name?: string | null; email: string }[]): Record<string, string> {
  return Object.fromEntries(members.map((m) => [m.user_id, m.name?.trim() || m.email]));
}
