"use client";

/** S-09: run a stored file again after a passing failure (ADR-0039); opens the new run. */
import { Button, Notice } from "@dcs/ui";
import { useRouter } from "next/navigation";
import { useState, useTransition } from "react";

import type { RetryResult } from "@/app/(app)/sources/actions";

export interface RetryButtonProps {
  sourceId: string;
  runId: string;
  retry: (sourceId: string, runId: string) => Promise<RetryResult>;
}

export function RetryButton({ sourceId, runId, retry }: RetryButtonProps) {
  const router = useRouter();
  const [error, setError] = useState<string>();
  const [pending, startTransition] = useTransition();
  return (
    <div className="flex flex-col items-end gap-2">
      <Button
        disabled={pending}
        onClick={() => {
          setError(undefined);
          startTransition(async () => {
            const result = await retry(sourceId, runId);
            if (!result.ok) setError(result.error);
            else router.push(`/sources/${sourceId}/runs/${result.runId}`);
          });
        }}
      >
        {pending ? "Starting…" : "Run again"}
      </Button>
      {error ? <Notice tone="danger">{error}</Notice> : null}
    </div>
  );
}
