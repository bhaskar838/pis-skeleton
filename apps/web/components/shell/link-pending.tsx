"use client";

import { cn } from "@dcs/ui";
import { useLinkStatus } from "next/link";

import { t } from "@/lib/i18n";

/**
 * Loading state for app navigation, rendered inside a sidebar `<Link>`: a spinner while that page loads.
 *
 * The app has no route-level `loading.tsx` on purpose. With Next 15.5, a server action submitted right after a
 * client navigation into a `loading.tsx` boundary can leave the form pending forever (the action's update never
 * commits). Next 16 upgrade tracked in docs/phases/PHASE_0_5_GATE.md (known issues).
 */
export function LinkPending() {
  const { pending } = useLinkStatus();
  return (
    <span role="status" className="ml-auto inline-flex shrink-0 items-center">
      <span
        aria-hidden="true"
        className={cn(
          "h-3 w-3 rounded-full border-2 border-current border-t-transparent",
          pending ? "animate-spin opacity-100" : "opacity-0",
        )}
      />
      {pending ? <span className="sr-only">{t("state.loading.page")}</span> : null}
    </span>
  );
}
