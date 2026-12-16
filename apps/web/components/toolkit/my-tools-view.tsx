/**
 * T-04 my tools (SPEC §9.2 T-04, P3-T9c2): the organisation's toolkit, each tool with its tier, whether it is paused,
 * the version that runs, its schedule and its last run, and what a person may do: run it now (`tools:run`), pause or
 * resume it and set its schedule (`tools:manage`; P3-T7d3, ADR-0103 §5). Above them, the month's sandbox minutes
 * against the quota (ADR-0104). Rendered on the server; only the buttons and the forms are client components.
 */
import type { ToolActivation, ToolActivationList, ToolRunSummary, ToolScheduleChange } from "@dcs/api-client";
import {
  Badge,
  Button,
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
  EmptyState,
  Notice,
  relativeTime,
} from "@dcs/ui";
import Link from "next/link";

import type { RunResult } from "@/app/(app)/toolkit/mine/actions";
import type { ActionResult } from "@/app/(app)/toolkit/recommendation/actions";
import { MARKET, toolHref } from "@/lib/marketplace";
import { minutesView, scheduleText } from "@/lib/mytools";
import { capText } from "@/lib/recommendation";
import { runHref, statusView } from "@/lib/toolkit";

import { PauseToggle, RunNow, ScheduleEditor } from "./my-tools-actions";

export interface MyToolsViewProps {
  toolkit: ToolActivationList;
  /** Each tool's latest run; null when the person may not see runs (no `tools:run`). */
  lastRuns: Record<string, ToolRunSummary | undefined> | null;
  canRun: boolean;
  canManage: boolean;
  run: (toolId: string, params: Record<string, unknown>, key: string) => Promise<RunResult>;
  setStatus: (toolId: string, status: "active" | "paused") => Promise<ActionResult>;
  setSchedule: (toolId: string, schedule: ToolScheduleChange) => Promise<ActionResult>;
}

export function MyToolsView({ toolkit, lastRuns, canRun, canManage, run, setStatus, setSchedule }: MyToolsViewProps) {
  if (toolkit.items.length === 0) {
    return (
      <EmptyState
        title="No tools yet"
        description="Activate the tools recommended for your business, or find one in the marketplace."
        action={
          <div className="flex gap-2">
            <Button asChild>
              <Link href="/toolkit/recommendation">See what is recommended</Link>
            </Button>
            <Button asChild variant="outline">
              <Link href={MARKET}>Open the marketplace</Link>
            </Button>
          </div>
        }
      />
    );
  }
  const minutes = minutesView(toolkit.sandbox_minutes_month, toolkit.sandbox_minutes_quota);
  return (
    <div className="space-y-6">
      <p className="text-sm text-muted-foreground">
        {toolkit.items.length === 1 ? "1 tool" : `${toolkit.items.length} tools`} ·{" "}
        {capText(toolkit.primary_used, toolkit.primary_cap)} · {minutes.text}
      </p>
      {minutes.notice ? <Notice tone={minutes.notice.tone}>{minutes.notice.text}</Notice> : null}
      <div className="grid gap-4 md:grid-cols-2">
        {toolkit.items.map((a) => (
          <ToolCard
            key={a.tool_id}
            activation={a}
            last={lastRuns ? (lastRuns[a.tool_id] ?? null) : undefined}
            canRun={canRun}
            canManage={canManage}
            run={run}
            setStatus={setStatus}
            setSchedule={setSchedule}
          />
        ))}
      </div>
    </div>
  );
}

function ToolCard({
  activation: a,
  last,
  canRun,
  canManage,
  run,
  setStatus,
  setSchedule,
}: {
  activation: ToolActivation;
  /** null: no runs yet; undefined: not shown to this person. */
  last: ToolRunSummary | null | undefined;
  canRun: boolean;
  canManage: boolean;
  run: MyToolsViewProps["run"];
  setStatus: MyToolsViewProps["setStatus"];
  setSchedule: MyToolsViewProps["setSchedule"];
}) {
  const paused = a.status === "paused";
  return (
    <Card role="article" aria-label={a.name}>
      <CardHeader>
        <div className="flex items-start justify-between gap-2">
          <CardTitle>
            <Link href={toolHref(a.tool_id)} className="hover:underline">
              {a.name}
            </Link>
          </CardTitle>
          <div className="flex gap-1">
            <Badge tone={a.tier === "PRIMARY" ? "success" : "neutral"}>{a.tier === "PRIMARY" ? "Primary" : "Add-on"}</Badge>
            {paused ? <Badge tone="warning">Paused</Badge> : null}
          </div>
        </div>
        <CardDescription>
          {a.version ? `Version ${a.version}` : `No release of ${a.pinned_version} is available`} · kept to{" "}
          {a.pinned_version}
        </CardDescription>
      </CardHeader>
      <CardContent className="space-y-3 text-sm">
        <p>{scheduleText(a.schedule, paused)}</p>
        {last === undefined ? null : last === null ? (
          <p className="text-muted-foreground">No runs yet.</p>
        ) : (
          <p>
            <Link href={runHref(a.tool_id, last.id)} className="text-primary underline-offset-4 hover:underline">
              Last run
            </Link>{" "}
            <span className="text-muted-foreground">
              {statusView(last.status).label.toLowerCase()}, {relativeTime(last.requested_at)}
            </span>
          </p>
        )}
        <div className="flex flex-wrap items-start gap-2">
          {canRun && !paused && a.version ? (
            <RunNow toolId={a.tool_id} name={a.name} schema={a.params_schema} run={run} />
          ) : null}
          {canManage ? <PauseToggle toolId={a.tool_id} status={a.status} setStatus={setStatus} /> : null}
          {canManage ? (
            <ScheduleEditor
              toolId={a.tool_id}
              name={a.name}
              schedule={a.schedule}
              defaultCron={a.schedule_default}
              setSchedule={setSchedule}
            />
          ) : null}
        </div>
        {canRun && paused ? <p className="text-muted-foreground">Resume it to run it.</p> : null}
      </CardContent>
    </Card>
  );
}
