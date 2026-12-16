"use client";

/**
 * Approve, reject or comment on an action proposal (P3-T8c1, ADR-0106), for the people its level allows. The API
 * decides; its words are shown as they are. A level-4 proposal a person approved waits for a second person. Each
 * submission keeps its idempotency key until it is answered, so a double click decides once.
 */
import { Button, Notice } from "@dcs/ui";
import { useRouter } from "next/navigation";
import { useId, useState, useTransition } from "react";

import type { ActionResult } from "@/app/(app)/toolkit/recommendation/actions";
import { COMMENT_MAX } from "@/lib/proposals";

export type Decide = (
  proposalId: string,
  decision: "approve" | "reject" | "comment",
  comment: string,
  key: string,
) => Promise<ActionResult>;

export function ProposalActions({
  proposalId,
  title,
  offers,
  decide,
}: {
  proposalId: string;
  title: string;
  offers: { approve: boolean; reject: boolean; comment: boolean; secondNeeded: boolean };
  decide: Decide;
}) {
  const router = useRouter();
  const commentId = useId();
  const [comment, setComment] = useState("");
  const [answer, setAnswer] = useState<ActionResult | null>(null);
  const [key, setKey] = useState(() => crypto.randomUUID());
  const [pending, startTransition] = useTransition();

  function send(decision: "approve" | "reject" | "comment") {
    setAnswer(null);
    startTransition(async () => {
      const result = await decide(proposalId, decision, comment, key);
      setAnswer(result);
      setKey(crypto.randomUUID()); // answered: the next decision is a new one
      if (result.ok) {
        setComment("");
        router.refresh();
      }
    });
  }

  if (!offers.approve && !offers.reject && !offers.comment) return null;
  return (
    <div className="space-y-2 border-t pt-3">
      {offers.comment ? (
        <div className="space-y-1">
          <label htmlFor={commentId} className="text-xs font-medium">
            Comment (optional when you approve or reject)
          </label>
          <textarea
            id={commentId}
            value={comment}
            maxLength={COMMENT_MAX}
            rows={2}
            onChange={(e) => setComment(e.target.value)}
            className="flex w-full rounded-md border border-input bg-background px-3 py-2 text-sm placeholder:text-muted-foreground"
          />
        </div>
      ) : null}
      <div className="flex flex-wrap gap-2" role="group" aria-label={`Decide: ${title}`}>
        {offers.approve ? (
          <Button size="sm" disabled={pending} onClick={() => send("approve")}>
            Approve
          </Button>
        ) : null}
        {offers.reject ? (
          <Button size="sm" variant="outline" disabled={pending} onClick={() => send("reject")}>
            Reject
          </Button>
        ) : null}
        {offers.comment ? (
          <Button size="sm" variant="ghost" disabled={pending || comment.trim().length === 0} onClick={() => send("comment")}>
            Add comment
          </Button>
        ) : null}
      </div>
      {offers.secondNeeded ? (
        <p className="text-xs text-muted-foreground">You approved it: a second person must approve it too.</p>
      ) : null}
      {answer ? <Notice tone={answer.ok ? "success" : "danger"}>{answer.ok ? answer.message : answer.error}</Notice> : null}
    </div>
  );
}
