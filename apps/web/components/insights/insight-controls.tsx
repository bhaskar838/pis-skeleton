"use client";

/**
 * An insight's controls in T-06's feed (P3-T8c2, ADR-0107): pin or unpin it for the organisation, for people holding
 * `insights:pin` (the API decides), and copy its internal link, which opens only for the organisation's members.
 */
import { Button, Notice } from "@dcs/ui";
import { useRouter } from "next/navigation";
import { useState, useTransition } from "react";

import type { ActionResult } from "@/app/(app)/toolkit/recommendation/actions";
import { shareUrl } from "@/lib/feed";

export type Pin = (insightId: string, pinned: boolean) => Promise<ActionResult>;

export function InsightControls({
  insightId,
  title,
  pinned,
  pin,
}: {
  insightId: string;
  title: string;
  pinned: boolean;
  /** Only for people who may pin. */
  pin?: Pin;
}) {
  const router = useRouter();
  const [answer, setAnswer] = useState<ActionResult | null>(null);
  const [copied, setCopied] = useState(false);
  const [pending, startTransition] = useTransition();

  function toggle() {
    if (!pin) return;
    setAnswer(null);
    startTransition(async () => {
      const result = await pin(insightId, !pinned);
      setAnswer(result);
      if (result.ok) router.refresh();
    });
  }

  async function copy() {
    setAnswer(null);
    try {
      await navigator.clipboard.writeText(shareUrl(window.location.origin, insightId));
      setCopied(true);
      setTimeout(() => setCopied(false), 2000);
    } catch {
      setAnswer({ ok: false, error: "Could not copy. Open the insight and copy its address yourself." });
    }
  }

  return (
    <div className="flex flex-col items-end gap-1">
      <div className="flex gap-2" role="group" aria-label={`Share or pin: ${title}`}>
        <Button type="button" size="sm" variant="outline" onClick={copy}>
          {copied ? "Link copied" : "Copy link"}
        </Button>
        {pin ? (
          <Button type="button" size="sm" variant="outline" disabled={pending} onClick={toggle} aria-pressed={pinned}>
            {pinned ? "Unpin" : "Pin"}
          </Button>
        ) : null}
      </div>
      {answer && !answer.ok ? <Notice tone="danger">{answer.error}</Notice> : null}
    </div>
  );
}
