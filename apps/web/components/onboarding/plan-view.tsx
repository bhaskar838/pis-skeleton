"use client";

/**
 * O-03 the Acquisition Plan (P4-T9b, ADR-0145): per tool, the channel the API chose and what is offered now, the API's
 * coverage and what it misses, the effort, "Did you mean ...?" for the owner to confirm, the tool's other ways, and the
 * checklist (connect, upload and mark done, skip, put back). Every decision is the API's; this draws it.
 */
import type { AcquisitionPlanItem } from "@dcs/api-client";
import {
  Badge,
  Button,
  buttonVariants,
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
  EmptyState,
  Notice,
} from "@dcs/ui";
import Link from "next/link";
import { Fragment, useState, useTransition } from "react";

import type { PlanResult } from "@/app/(app)/onboarding/actions";
import { COVERAGE } from "@/lib/catalog";
import { actionFor, CHANNELS, channelLine, EFFORT, monogram, otherWays, progress } from "@/lib/plan";

export interface PlanViewProps {
  items: AcquisitionPlanItem[];
  canEdit: boolean;
  take: (itemId: string) => Promise<PlanResult>;
  mark: (itemId: string, status: "planned" | "connected" | "skipped") => Promise<PlanResult>;
}

export function PlanView({ items: initial, canEdit, take, mark }: PlanViewProps) {
  const [items, setItems] = useState(initial);
  const [error, setError] = useState<string>();
  const [pending, startTransition] = useTransition();

  function act(run: () => Promise<PlanResult>) {
    setError(undefined);
    startTransition(async () => {
      const result = await run();
      if (!result.ok) setError(result.error);
      else setItems(result.items);
    });
  }

  if (items.length === 0) {
    return (
      <EmptyState
        title="No plan yet"
        description="List the tools you use and DCS works out how to bring each one's data."
        action={
          <Link href="/onboarding/tools" className={buttonVariants({})}>
            List your tools
          </Link>
        }
      />
    );
  }

  const { done, total, skipped } = progress(items);
  return (
    <div className="flex flex-col gap-6">
      <section aria-label="Progress" className="flex flex-col gap-2">
        <p className="text-sm">
          {done} of {total} {total === 1 ? "tool" : "tools"} done{skipped ? ` · ${skipped} skipped` : ""}
        </p>
        <progress className="h-2 w-full" value={done} max={Math.max(total, 1)} aria-label="Tools done" />
      </section>
      {error ? <Notice tone="danger">{error}</Notice> : null}
      <ul className="flex flex-col gap-4">
        {items.map((item) => (
          <li key={item.id}>
            <PlanItemCard item={item} canEdit={canEdit} pending={pending} act={act} take={take} mark={mark} />
          </li>
        ))}
      </ul>
      <div className="flex flex-wrap items-center gap-4 text-sm">
        <Link href="/onboarding/status" className={buttonVariants({})}>
          Follow progress
        </Link>
        <Link href="/onboarding/tools" className="text-primary underline-offset-4 hover:underline">
          Change my tools
        </Link>
      </div>
    </div>
  );
}

interface CardProps extends Omit<PlanViewProps, "items"> {
  item: AcquisitionPlanItem;
  pending: boolean;
  act: (run: () => Promise<PlanResult>) => void;
}

function PlanItemCard({ item, canEdit, pending, act, take, mark }: CardProps) {
  const name = item.display_name ?? item.tool_label;
  const action = actionFor(item);
  const others = otherWays(item);
  return (
    <article aria-label={name}>
      <Card className={item.status === "skipped" ? "opacity-70" : undefined}>
        <CardHeader className="flex flex-row items-start gap-3">
          <span
            aria-hidden
            className="flex h-9 w-9 shrink-0 items-center justify-center rounded-md bg-muted text-xs font-semibold text-muted-foreground"
          >
            {monogram(name)}
          </span>
          <div className="min-w-0 flex-1">
            <CardTitle>{name}</CardTitle>
            <CardDescription>{channelLine(item)}</CardDescription>
          </div>
          {item.status === "connected" ? (
            <Badge tone="success">Done</Badge>
          ) : item.status === "skipped" ? (
            <Badge>Skipped</Badge>
          ) : null}
        </CardHeader>
        <CardContent className="flex flex-col gap-3 text-sm">
          {item.suggestion && item.match === "none" ? (
            <div className="flex flex-wrap items-center gap-3">
              <span>Did you mean {item.suggestion.display_name}?</span>
              <Button
                size="sm"
                variant="outline"
                disabled={!canEdit || pending}
                onClick={() => act(() => take(item.id))}
              >
                Yes, it is
              </Button>
            </div>
          ) : null}
          <dl className="grid grid-cols-[auto_1fr] gap-x-4 gap-y-1">
            {item.coverage ? (
              <>
                <dt className="text-muted-foreground">Coverage</dt>
                <dd>{COVERAGE[item.coverage].label}</dd>
              </>
            ) : null}
            {item.missing.length > 0 ? (
              <>
                <dt className="text-muted-foreground">Not through the API</dt>
                <dd>
                  {item.missing.join(", ")}
                  {item.complement ? ` (${CHANNELS[item.complement].toLowerCase()} for these)` : ""}
                </dd>
              </>
            ) : null}
            <dt className="text-muted-foreground">Effort</dt>
            <dd>{EFFORT[item.effort]}</dd>
            {others.length > 0 ? (
              <>
                <dt className="text-muted-foreground">Other ways</dt>
                <dd>
                  {others.map((o, i) => (
                    <Fragment key={o.channel}>
                      {i > 0 ? ", " : null}
                      {canEdit && o.href ? (
                        <Link href={o.href} className="text-primary underline-offset-4 hover:underline">
                          {o.label}
                        </Link>
                      ) : (
                        o.label
                      )}
                    </Fragment>
                  ))}
                </dd>
              </>
            ) : null}
          </dl>
          {canEdit ? (
            <div className="flex flex-wrap gap-2">
              {action ? (
                <Link href={action.href} className={buttonVariants({ size: "sm" })}>
                  {action.label}
                </Link>
              ) : null}
              {item.status === "planned" && item.available.includes("FILE") ? (
                <Button
                  size="sm"
                  variant="outline"
                  disabled={pending}
                  onClick={() => act(() => mark(item.id, "connected"))}
                >
                  Mark done
                </Button>
              ) : null}
              {item.status === "planned" ? (
                <Button
                  size="sm"
                  variant="ghost"
                  disabled={pending}
                  onClick={() => act(() => mark(item.id, "skipped"))}
                >
                  Skip for now
                </Button>
              ) : (
                <Button
                  size="sm"
                  variant="ghost"
                  disabled={pending}
                  onClick={() => act(() => mark(item.id, "planned"))}
                >
                  {item.status === "skipped" ? "Put back" : "Not done yet"}
                </Button>
              )}
            </div>
          ) : null}
        </CardContent>
      </Card>
    </article>
  );
}
