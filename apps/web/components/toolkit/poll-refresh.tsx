"use client";

/** Refreshes the page's server data every few seconds while it is shown: a run that is not over yet (P3-T8a2). */
import { useRouter } from "next/navigation";
import { useEffect } from "react";

export const POLL_MS = 3000;

export function PollRefresh({ everyMs = POLL_MS }: { everyMs?: number }) {
  const router = useRouter();
  useEffect(() => {
    const id = setInterval(() => router.refresh(), everyMs);
    return () => clearInterval(id);
  }, [router, everyMs]);
  return null;
}
