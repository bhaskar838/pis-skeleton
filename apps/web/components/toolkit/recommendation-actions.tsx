"use client";

/**
 * T-01's two actions (P3-T9a): activate a tool, and ask for a new assessment. Each calls its server action and says
 * what happened; the API decides. After an assessment is asked for, the page refreshes for a while, so the new
 * recommendation shows when the workflow has written it (ADR-0092).
 */
import { Button, Notice } from "@dcs/ui";
import { useRouter } from "next/navigation";
import { useEffect, useState, useTransition } from "react";

import type { ActionResult } from "@/app/(app)/toolkit/recommendation/actions";

export const WATCH_MS = 3000;
export const WATCH_TIMES = 10;

type Said = { tone: "success" | "danger"; text: string } | null;

function said(result: ActionResult): Said {
  return result.ok ? { tone: "success", text: result.message } : { tone: "danger", text: result.error };
}

export function ActivateButton({
  toolId,
  label,
  activate,
}: {
  toolId: string;
  label: string;
  activate: (toolId: string) => Promise<ActionResult>;
}) {
  const [message, setMessage] = useState<Said>(null);
  const [pending, startTransition] = useTransition();
  return (
    <div className="space-y-2">
      <Button
        size="sm"
        disabled={pending}
        onClick={() => startTransition(async () => setMessage(said(await activate(toolId))))}
      >
        {pending ? "Activating…" : label}
      </Button>
      {message ? <Notice tone={message.tone}>{message.text}</Notice> : null}
    </div>
  );
}

export function AssessButton({ assess, label = "Assess again" }: { assess: () => Promise<ActionResult>; label?: string }) {
  const router = useRouter();
  const [message, setMessage] = useState<Said>(null);
  const [watching, setWatching] = useState(false);
  const [pending, startTransition] = useTransition();

  useEffect(() => {
    if (!watching) return;
    let times = 0;
    const id = setInterval(() => {
      router.refresh();
      times += 1;
      if (times >= WATCH_TIMES) {
        clearInterval(id);
        setWatching(false);
      }
    }, WATCH_MS);
    return () => clearInterval(id);
  }, [watching, router]);

  return (
    <div className="flex flex-col items-end gap-2">
      <Button
        variant="outline"
        size="sm"
        disabled={pending || watching}
        onClick={() =>
          startTransition(async () => {
            const result = await assess();
            setMessage(said(result));
            setWatching(result.ok);
          })
        }
      >
        {pending ? "Asking…" : label}
      </Button>
      {message ? <Notice tone={message.tone}>{message.text}</Notice> : null}
    </div>
  );
}
