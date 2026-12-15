/**
 * T-01 toolkit recommendation (SPEC §9.2 T-01, P3-T9a): the latest assessment by status, each tool with why, what
 * unlocks it when it is locked, and what can be done; what changed since the last assessment first. Rendered on the
 * server; only the buttons are client components. A tool's name and the explanation's words are text, never HTML.
 */
import type { Recommendation, RecommendationItem, ToolActivationList } from "@dcs/api-client";
import { Badge, Card, CardContent, CardDescription, CardHeader, CardTitle, relativeTime } from "@dcs/ui";
import Link from "next/link";

import type { ActionResult } from "@/app/(app)/toolkit/recommendation/actions";
import { toolHref } from "@/lib/marketplace";
import {
  actionFor,
  capText,
  changeView,
  relevanceText,
  SECTION,
  sections,
  type ToolAction,
  UNLOCK_HREF,
  unlockLines,
} from "@/lib/recommendation";

import { ActivateButton } from "./recommendation-actions";

export interface RecommendationViewProps {
  recommendation: Recommendation;
  toolkit: ToolActivationList;
  canManage: boolean;
  activate: (toolId: string) => Promise<ActionResult>;
}

const CHANGE_CLASS = { success: "text-success", warning: "text-warning", danger: "text-destructive", neutral: "" } as const;

export function RecommendationView({ recommendation, toolkit, canManage, activate }: RecommendationViewProps) {
  const groups = sections(recommendation.items);
  const rec = recommendation;
  return (
    <div className="space-y-8">
      <p className="text-sm text-muted-foreground">
        Assessment {rec.version} · {relativeTime(rec.created_at)} · {capText(toolkit.primary_used, toolkit.primary_cap)}
        {toolkit.addons_free ? " · add-ons are free for now" : ""}
      </p>

      {rec.changes.length > 0 ? (
        <Card>
          <CardHeader>
            <CardTitle>Since the last assessment</CardTitle>
            <CardDescription>What changed from assessment {rec.previous_version}.</CardDescription>
          </CardHeader>
          <CardContent>
            <ul className="space-y-1 text-sm" aria-label="Changes since the last assessment">
              {rec.changes.map((c) => {
                const view = changeView(c);
                return (
                  <li key={c.tool_id} className={CHANGE_CLASS[view.tone]}>
                    {view.text}
                  </li>
                );
              })}
            </ul>
          </CardContent>
        </Card>
      ) : null}

      {groups.length === 0 ? (
        <p className="text-sm">No tools are available yet. New ones are assessed for your business as they arrive.</p>
      ) : null}

      {groups.map(({ status, items }) => (
        <section key={status} aria-labelledby={`section-${status}`} className="space-y-3">
          <div>
            <h2 id={`section-${status}`} className="text-lg font-semibold">
              {SECTION[status].title}
            </h2>
            <p className="text-sm text-muted-foreground">{SECTION[status].description}</p>
          </div>
          <div className="grid gap-4 md:grid-cols-2">
            {items.map((item) => (
              <ToolCard
                key={item.tool_id}
                item={item}
                action={actionFor(item, toolkit, canManage)}
                activate={activate}
              />
            ))}
          </div>
        </section>
      ))}
    </div>
  );
}

function ToolCard({
  item,
  action,
  activate,
}: {
  item: RecommendationItem;
  action: ToolAction;
  activate: (toolId: string) => Promise<ActionResult>;
}) {
  const lines = item.status === "locked" ? unlockLines(item.unlock_hints) : [];
  return (
    <Card role="article" aria-label={item.name}>
      <CardHeader>
        <div className="flex items-start justify-between gap-2">
          <CardTitle>
            <Link href={toolHref(item.tool_id)} className="hover:underline">
              {item.name}
            </Link>
          </CardTitle>
          <Badge tone={SECTION[item.status].tone}>{SECTION[item.status].badge}</Badge>
        </div>
        <CardDescription>
          {item.category} · version {item.version} · {relevanceText(item.relevance)}
        </CardDescription>
      </CardHeader>
      <CardContent className="space-y-3 text-sm">
        <p>{item.explanation.text}</p>
        {item.status === "locked" ? (
          <div className="space-y-1">
            {lines.length > 0 ? (
              <ul className="list-disc pl-5" aria-label={`What unlocks ${item.name}`}>
                {lines.map((line) => (
                  <li key={line}>{line}</li>
                ))}
              </ul>
            ) : null}
            <Link href={UNLOCK_HREF} className="text-primary underline-offset-4 hover:underline">
              Upload an export to unlock it
            </Link>
          </div>
        ) : null}
        <ActionView item={item} action={action} activate={activate} />
      </CardContent>
    </Card>
  );
}

/** What a person may do with the tool: shared with T-03 (P3-T9b2). */
export function ActionView({
  item,
  action,
  activate,
}: {
  item: RecommendationItem;
  action: ToolAction;
  activate: (toolId: string) => Promise<ActionResult>;
}) {
  switch (action.kind) {
    case "activated": {
      const a = action.activation;
      const running = a.version ? `runs version ${a.version}` : `no release of ${a.pinned_version} is available`;
      return (
        <div className="space-y-2">
          <p>
            <Badge tone="success">{a.status === "paused" ? "Paused" : "In your toolkit"}</Badge>{" "}
            {a.tier === "ADDON" ? "Add-on" : "Primary"}, {running}.
          </p>
          {action.update ? (
            <ActivateButton toolId={item.tool_id} label={`Move to version ${action.update}`} activate={activate} />
          ) : null}
        </div>
      );
    }
    case "activate":
      return (
        <ActivateButton
          toolId={item.tool_id}
          label={action.tier === "PRIMARY" ? "Activate" : "Activate add-on"}
          activate={activate}
        />
      );
    case "cap_full":
      return (
        <p className="text-muted-foreground">
          All {action.cap} primary places in your plan are taken, so this one cannot be activated now.
        </p>
      );
    case "addon_closed":
      return <p className="text-muted-foreground">Add-ons can be bought once billing is available.</p>;
    case "needs_data":
    case "none":
      return null;
  }
}
