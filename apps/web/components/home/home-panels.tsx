/**
 * H-01's panels (P3-T9d, ADR-0108): the pipeline health strip, "Needs your attention", the toolkit summary and the
 * latest insights. Server components: the page reads the APIs and passes what the person may see; a tool's words are
 * text.
 */
import type { FeedInsight } from "@dcs/api-client";
import { Badge, Button, Card, CardContent, CardHeader, CardTitle, relativeTime } from "@dcs/ui";
import { BellRing, Lightbulb, Sparkles } from "lucide-react";
import Link from "next/link";

import { shareHref } from "@/lib/feed";
import type { Task, Tile } from "@/lib/home";

const LINK = "text-primary underline-offset-4 hover:underline";
const IMPORTANCE = { low: "neutral", medium: "primary", high: "warning", critical: "danger" } as const;

/** The pipeline health strip: one tile per figure, each a link to where it comes from. */
export function HealthStrip({ tiles, label }: { tiles: Tile[]; label: string }) {
  if (tiles.length === 0) return null;
  return (
    <ul className="grid gap-3 sm:grid-cols-2 lg:grid-cols-4" aria-label={label}>
      {tiles.map((tile) => (
        <li key={tile.title}>
          <Link href={tile.href} className="block rounded-lg border bg-card p-4 hover:bg-muted">
            <span className="flex items-center justify-between gap-2 text-xs text-muted-foreground">
              {tile.title}
              <Badge tone={tile.tone}>{tile.detail}</Badge>
            </span>
            <span className="mt-2 block text-lg font-semibold">{tile.value}</span>
          </Link>
        </li>
      ))}
    </ul>
  );
}

export function AttentionPanel({ title, empty, tasks }: { title: string; empty: string; tasks: Task[] }) {
  return (
    <Card>
      <CardHeader>
        <CardTitle className="flex items-center gap-2">
          <BellRing className="h-4 w-4" aria-hidden /> {title}
        </CardTitle>
      </CardHeader>
      <CardContent>
        {tasks.length === 0 ? (
          <p className="text-sm text-muted-foreground">{empty}</p>
        ) : (
          <ul className="flex flex-col gap-2">
            {tasks.map((a) => (
              <li key={`${a.href}-${a.text}`} className="flex items-center justify-between gap-3 text-sm">
                <span>{a.text}</span>
                <Button asChild size="sm" variant="outline">
                  <Link href={a.href}>Open</Link>
                </Button>
              </li>
            ))}
          </ul>
        )}
      </CardContent>
    </Card>
  );
}

export function ToolkitPanel({ title, empty, lines }: { title: string; empty: string; lines: string[] }) {
  return (
    <Card>
      <CardHeader>
        <CardTitle className="flex items-center gap-2">
          <Sparkles className="h-4 w-4" aria-hidden /> {title}
        </CardTitle>
      </CardHeader>
      <CardContent className="space-y-3">
        {lines.length === 0 ? (
          <p className="text-sm text-muted-foreground">{empty}</p>
        ) : (
          <ul className="space-y-1 text-sm">
            {lines.map((line) => (
              <li key={line}>{line}</li>
            ))}
          </ul>
        )}
        <p className="flex gap-4 text-sm">
          <Link href="/toolkit/mine" className={LINK}>
            My tools
          </Link>
          <Link href="/toolkit/recommendation" className={LINK}>
            Recommendation
          </Link>
        </p>
      </CardContent>
    </Card>
  );
}

export function InsightsPanel({
  title,
  empty,
  items,
  now,
}: {
  title: string;
  empty: string;
  items: FeedInsight[];
  now: Date;
}) {
  return (
    <Card>
      <CardHeader>
        <CardTitle className="flex items-center gap-2">
          <Lightbulb className="h-4 w-4" aria-hidden /> {title}
        </CardTitle>
      </CardHeader>
      <CardContent className="space-y-3">
        {items.length === 0 ? (
          <p className="text-sm text-muted-foreground">{empty}</p>
        ) : (
          <ul className="space-y-2" aria-label={title}>
            {items.map((i) => (
              <li key={i.id} className="flex items-start justify-between gap-3 text-sm">
                <span>
                  <Link href={shareHref(i.id)} className={LINK}>
                    {i.title}
                  </Link>
                  <span className="block text-xs text-muted-foreground">
                    <span className="font-mono">{i.tool_id}</span> · {relativeTime(i.created_at, now)}
                  </span>
                </span>
                <Badge tone={IMPORTANCE[i.importance as keyof typeof IMPORTANCE] ?? "neutral"}>{i.importance}</Badge>
              </li>
            ))}
          </ul>
        )}
        <p className="text-sm">
          <Link href="/insights" className={LINK}>
            All insights
          </Link>
        </p>
      </CardContent>
    </Card>
  );
}
