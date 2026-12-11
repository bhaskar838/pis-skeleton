"use client";

/**
 * D-04 review queue (SPEC §9 D-04, ADR-0063): every item that waits for a person, most urgent first. A mapping is
 * checked in the Workbench; versions whose dry run passed can be accepted together, and any open version rejected
 * together, after the person confirms. The API checks each decision; the buttons a role cannot use are not shown.
 */
import type { ReviewItem } from "@dcs/api-client";
import { Badge, Button, Notice, relativeTime, Table, TBody, TD, TH, THead, TR } from "@dcs/ui";
import Link from "next/link";
import { useMemo, useState, useTransition } from "react";

import type { BulkResult } from "@/app/(app)/studio/reviews/actions";
import {
  BULK_LIMIT,
  bulkAcceptable,
  bulkRejectable,
  bulkSummary,
  byPriority,
  failedChecks,
  itemHref,
  kindLabel,
  priority,
  PRIORITY_LABEL,
  PRIORITY_TONE,
  reasons,
  reasonText,
  specOf,
} from "@/lib/reviews";

type Decision = "accept" | "reject";

export interface ReviewQueueProps {
  items: ReviewItem[];
  canDecide: boolean;
  decideMany: (specIds: string[], decision: Decision) => Promise<BulkResult>;
}

export function ReviewQueue({ items, canDecide, decideMany }: ReviewQueueProps) {
  const sorted = useMemo(() => byPriority(items), [items]);
  const [selected, setSelected] = useState<Set<string>>(new Set());
  const [confirming, setConfirming] = useState<Decision | null>(null);
  const [message, setMessage] = useState<{ tone: "success" | "warning" | "danger"; text: string; problems: string[] } | null>(null);
  const [pending, startTransition] = useTransition();

  const selectable = canDecide ? sorted.filter(bulkRejectable) : [];
  const chosen = sorted.filter((item) => selected.has(item.id));
  const accepting = chosen.filter(bulkAcceptable);
  const allChosen = selectable.length > 0 && selectable.every((item) => selected.has(item.id));
  const names = new Map(sorted.map((item) => [specOf(item)?.specId, item.dataset_name ?? item.dataset_id ?? item.id]));

  function toggle(id: string) {
    setConfirming(null);
    setSelected((now) => {
      const next = new Set(now);
      if (next.has(id)) next.delete(id);
      else if (next.size < BULK_LIMIT) next.add(id);
      return next;
    });
  }

  function toggleAll() {
    setConfirming(null);
    setSelected(allChosen ? new Set() : new Set(selectable.slice(0, BULK_LIMIT).map((item) => item.id)));
  }

  function run(decision: Decision) {
    const targets = decision === "accept" ? accepting : chosen;
    const specIds = targets.map((item) => specOf(item)?.specId).filter((id): id is string => Boolean(id));
    setConfirming(null);
    startTransition(async () => {
      const result = await decideMany(specIds, decision);
      if (!result.ok) {
        setMessage({ tone: "danger", text: result.error, problems: [] });
        return;
      }
      const failed = result.outcomes.filter((o) => !o.ok);
      setMessage({
        tone: failed.length === 0 ? "success" : failed.length === result.outcomes.length ? "danger" : "warning",
        text: bulkSummary(decision, result.outcomes),
        problems: failed.map((o) => `${names.get(o.specId) ?? o.specId}: ${o.error ?? "not decided"}`),
      });
      setSelected(new Set());
    });
  }

  return (
    <div className="space-y-4">
      {message ? (
        <Notice tone={message.tone}>
          <p>{message.text}</p>
          {message.problems.length ? (
            <ul className="mt-1 list-disc pl-5">
              {message.problems.map((p) => (
                <li key={p}>{p}</li>
              ))}
            </ul>
          ) : null}
        </Notice>
      ) : null}

      {canDecide && selectable.length > 0 ? (
        <div className="flex flex-wrap items-center gap-2" role="toolbar" aria-label="Bulk actions">
          <span className="text-sm text-muted-foreground">{chosen.length} selected</span>
          {confirming ? (
            <>
              <span className="text-sm">
                {confirming === "accept"
                  ? `Accept ${accepting.length} ${accepting.length === 1 ? "version" : "versions"}? Each is loaded into the business model.`
                  : `Reject ${chosen.length} ${chosen.length === 1 ? "version" : "versions"}?`}
              </span>
              <Button size="sm" onClick={() => run(confirming)} disabled={pending}>
                Yes
              </Button>
              <Button size="sm" variant="ghost" onClick={() => setConfirming(null)} disabled={pending}>
                No
              </Button>
            </>
          ) : (
            <>
              <Button size="sm" onClick={() => setConfirming("accept")} disabled={pending || accepting.length === 0}>
                Accept selected ({accepting.length})
              </Button>
              <Button size="sm" variant="outline" onClick={() => setConfirming("reject")} disabled={pending || chosen.length === 0}>
                Reject selected ({chosen.length})
              </Button>
              {chosen.length > accepting.length ? (
                <span className="text-xs text-muted-foreground">
                  A version whose dry run did not pass, or that would replace a live one, is accepted in the Workbench.
                </span>
              ) : null}
            </>
          )}
          {pending ? <span className="text-sm text-muted-foreground">Working…</span> : null}
        </div>
      ) : null}

      <div className="overflow-x-auto">
        <Table aria-label="Review items">
          <THead>
            <TR>
              {canDecide && selectable.length > 0 ? (
                <TH className="w-8">
                  <input type="checkbox" aria-label="Select every mapping" checked={allChosen} onChange={toggleAll} disabled={pending} />
                </TH>
              ) : null}
              <TH>Priority</TH>
              <TH>What</TH>
              <TH>Dataset</TH>
              <TH>Why</TH>
              <TH>Opened</TH>
            </TR>
          </THead>
          <TBody>
            {sorted.map((item) => {
              const level = priority(item);
              const href = itemHref(item);
              const checks = failedChecks(item);
              const name = item.dataset_name ?? item.dataset_id ?? "—";
              return (
                <TR key={item.id}>
                  {canDecide && selectable.length > 0 ? (
                    <TD>
                      {bulkRejectable(item) ? (
                        <input
                          type="checkbox"
                          aria-label={`Select ${name}`}
                          checked={selected.has(item.id)}
                          onChange={() => toggle(item.id)}
                          disabled={pending}
                        />
                      ) : null}
                    </TD>
                  ) : null}
                  <TD>
                    <Badge tone={PRIORITY_TONE[level]}>{PRIORITY_LABEL[level]}</Badge>
                  </TD>
                  <TD>
                    {kindLabel(item.kind)}
                    {typeof item.payload.version === "number" ? (
                      <span className="text-muted-foreground"> · v{item.payload.version}</span>
                    ) : null}
                    {typeof item.payload.target_entity === "string" ? (
                      <span className="text-muted-foreground"> · {item.payload.target_entity}</span>
                    ) : null}
                  </TD>
                  <TD>
                    {href ? (
                      <Link href={href} className="font-medium hover:underline">
                        {name}
                      </Link>
                    ) : (
                      name
                    )}
                  </TD>
                  <TD>
                    <ul className="space-y-0.5">
                      {reasons(item).map((r) => (
                        <li key={r}>{reasonText(r)}</li>
                      ))}
                    </ul>
                    {checks.length ? <p className="text-xs text-muted-foreground">Failed: {checks.join(", ")}</p> : null}
                  </TD>
                  <TD>
                    <time dateTime={item.created_at}>{relativeTime(item.created_at)}</time>
                  </TD>
                </TR>
              );
            })}
          </TBody>
        </Table>
      </div>
    </div>
  );
}
