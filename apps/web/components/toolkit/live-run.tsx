"use client";

/**
 * Follows a run that is not over yet (P3-T7c2, ADR-0102): the page's server data is read again when the tool runner
 * says the run changed (`tool_run.updated`, which carries IDs and states only), and once when the subscription
 * starts. While there is no subscription (not yet, lost, or no realtime URL) the page polls instead.
 */
import { useRouter } from "next/navigation";
import { useState } from "react";

import { useLiveEvents } from "@/components/shell/live";

import { POLL_MS, PollRefresh } from "./poll-refresh";

export const RUN_EVENT = "tool_run.updated";

export function LiveRun({
  orgId,
  runId,
  realtimeUrl,
  everyMs = POLL_MS,
}: {
  orgId: string;
  runId: string;
  realtimeUrl?: string;
  everyMs?: number;
}) {
  const router = useRouter();
  const [live, setLive] = useState(false);
  useLiveEvents(
    orgId,
    (e) => {
      if (e.type === RUN_EVENT && e.run_id === runId) router.refresh();
    },
    realtimeUrl,
    () => {
      setLive(true);
      router.refresh();
    },
    () => setLive(false),
  );
  return live ? null : <PollRefresh everyMs={everyMs} />;
}
