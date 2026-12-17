/**
 * An action proposal as a run kept it (P3-T8b1, ADR-0105), with the decisions people made about it and, on a page
 * that lets people decide, the controls its level allows them (P3-T8c1, ADR-0106). Its own module: T-05's run view
 * shows the proposals no insight shows, without the chart renderer. The tool's words are text; links go to D-07 only.
 */
import type { RunActionProposal } from "@dcs/api-client";
import { Badge, formatDateTime, formatNumber, Notice, type TenantLocale } from "@dcs/ui";
import Link from "next/link";

import { governanceText, payloadRows, recordHref } from "@/lib/insights";
import { approvalText, decisionLine, type Deciding, offers } from "@/lib/proposals";

import { type Decide, ProposalActions } from "./proposal-actions";

const LINK = "text-primary underline-offset-4 hover:underline";

/** What a page that lets people decide passes down: who they are, and the server action. */
export interface DecideWith {
  deciding: Deciding;
  decide: Decide;
}

function asString(v: unknown): string | null {
  return typeof v === "string" && v.length > 0 ? v : null;
}

/**
 * An action proposal, as the result kept it: what it would do, to what, and why; the decisions people made about it;
 * and, on a page that passes `decideWith`, the controls its level allows the person (P3-T8c1, ADR-0106).
 */
export function ProposalCard({
  proposal,
  locale,
  decideWith,
}: {
  proposal: RunActionProposal | undefined;
  locale: TenantLocale;
  decideWith?: DecideWith;
}) {
  if (!proposal) return <Notice tone="warning">This proposal was not kept with the run.</Notice>;
  const doc = proposal.proposal;
  const target = typeof doc.target === "object" && doc.target !== null ? (doc.target as Record<string, unknown>) : {};
  const entity = asString(target.entity);
  const ids = Array.isArray(target.ids) ? target.ids.filter((id): id is string => typeof id === "string") : [];
  const links = ids.map((id) => ({ id, href: recordHref(entity ?? undefined, id) })).filter((r) => r.href !== null).slice(0, 5);
  const rationale = asString(doc.rationale);
  const expires = asString(doc.expires_at);
  const payload = payloadRows(doc.payload);
  const waiting = approvalText(proposal);
  return (
    <section className="space-y-2 rounded-md border p-4 text-sm" aria-label={`Proposed: ${proposal.title}`}>
      <div className="flex flex-wrap items-start justify-between gap-2">
        <h3 className="font-medium">{proposal.title}</h3>
        <span className="flex items-center gap-2 text-xs text-muted-foreground">
          {governanceText(proposal.governance_level)}
          <Badge tone={proposal.status === "open" ? "primary" : "neutral"}>{proposal.status}</Badge>
          {waiting ? <span>{waiting}</span> : null}
        </span>
      </div>
      {rationale ? <p className="whitespace-pre-line">{rationale}</p> : null}
      {entity && ids.length > 0 ? (
        <p className="text-muted-foreground">
          For {formatNumber(ids.length, locale)} {entity.replaceAll("_", " ")} {ids.length === 1 ? "record" : "records"}
          {links.length > 0 ? ": " : ""}
          {links.map((r, i) => (
            <span key={r.id}>
              {i > 0 ? ", " : ""}
              <Link href={r.href as string} className={LINK}>
                {r.id.slice(0, 8)}
              </Link>
            </span>
          ))}
          {ids.length > links.length && links.length > 0 ? ` and ${formatNumber(ids.length - links.length, locale)} more` : ""}
        </p>
      ) : null}
      {payload.length > 0 ? (
        <dl className="grid grid-cols-[auto_1fr] gap-x-4 gap-y-1 text-xs">
          {payload.map((p) => (
            <div key={p.key} className="contents">
              <dt className="text-muted-foreground">{p.key}</dt>
              <dd className="break-all font-mono">{p.value}</dd>
            </div>
          ))}
        </dl>
      ) : null}
      {expires ? <p className="text-xs text-muted-foreground">Open until {formatDateTime(expires, locale)}</p> : null}
      {proposal.decisions.length > 0 ? (
        <ol className="space-y-1 border-t pt-2 text-xs" aria-label="Decisions">
          {proposal.decisions.map((d, i) => (
            <li key={`${d.decided_at}-${i}`}>
              <span className="font-medium">{decisionLine(d, decideWith?.deciding ?? { me: "", names: {} })}</span>
              <span className="text-muted-foreground"> · {formatDateTime(d.decided_at, locale)}</span>
              {d.comment ? <p className="whitespace-pre-line">{d.comment}</p> : null}
            </li>
          ))}
        </ol>
      ) : null}
      <p className="text-xs text-muted-foreground">Proposals are never carried out on their own.</p>
      {decideWith ? (
        <ProposalActions
          proposalId={proposal.id}
          title={proposal.title}
          offers={offers(proposal, decideWith.deciding)}
          decide={decideWith.decide}
        />
      ) : null}
    </section>
  );
}
