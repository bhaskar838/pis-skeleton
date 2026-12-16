/**
 * T-06's insights feed (P3-T8c2, ADR-0107): one card per insight with where it came from, its pin and its controls;
 * the filters as a plain GET form; the proposals waiting for a decision. Insights are drawn by `InsightView` (every
 * block, ADR-0105) and proposals by `ProposalCard` (ADR-0106); a tool's words are always text.
 */
import type { FeedInsight, ProposalItem } from "@dcs/api-client";
import { Badge, Button, formatDateTime, Notice, type TenantLocale } from "@dcs/ui";
import Link from "next/link";

import {
  type FeedFilter,
  filterHref,
  IMPORTANCE,
  insightOf,
  PERIODS,
  pinLine,
  Q_MAX,
  runHref,
  shareHref,
} from "@/lib/feed";

import { InsightControls, type Pin } from "./insight-controls";
import { InsightView } from "./insight-view";
import { type DecideWith, ProposalCard } from "./proposal-card";

const LINK = "text-primary underline-offset-4 hover:underline";
const FIELD = "h-9 rounded-md border border-border bg-background px-2 text-sm";
const LEVEL_WORDS: Record<string, string> = {
  medium: "Medium and above",
  high: "High and above",
  critical: "Critical only",
};

export interface Who {
  me: string;
  names: Record<string, string>;
}

/** One insight of the feed: its tool and run, whether it is from the tool's latest run, its pin, and its controls. */
export function FeedCard({
  item,
  locale,
  who,
  pin,
  decideWith,
}: {
  item: FeedInsight;
  locale: TenantLocale;
  who: Who;
  pin?: Pin;
  decideWith?: DecideWith;
}) {
  const insight = insightOf(item);
  return (
    <article className="space-y-2" aria-label={item.title}>
      <div className="flex flex-wrap items-start justify-between gap-2">
        <p className="text-xs text-muted-foreground">
          <span className="font-mono">{item.tool_id}</span>
          {" · "}
          <Link href={runHref(item)} className={LINK}>
            Run of {formatDateTime(item.run_finished_at ?? item.created_at, locale)}
          </Link>
          {item.latest ? null : " · an earlier run"}
          {item.pin ? (
            <>
              {" · "}
              <Badge tone="primary">{pinLine(item.pin, who)}</Badge>
            </>
          ) : null}
          {" · "}
          <Link href={shareHref(item.id)} className={LINK}>
            Open
          </Link>
        </p>
        <InsightControls insightId={item.id} title={item.title} pinned={item.pin !== null} pin={pin} />
      </div>
      {insight ? (
        <InsightView insight={insight} locale={locale} proposals={item.proposals} decideWith={decideWith} />
      ) : (
        <Notice tone="warning">This insight cannot be shown: it does not keep to the result contract.</Notice>
      )}
    </article>
  );
}

/** The filters, in the page's address: a GET form, so every view of the feed can be linked and reloaded. */
export function FeedFilters({ filter, tools }: { filter: FeedFilter; tools: string[] }) {
  return (
    <form method="get" action="/insights" className="flex flex-wrap items-end gap-3" aria-label="Filter insights">
      <label className="flex flex-col gap-1 text-xs font-medium">
        Search
        <input
          type="search"
          name="q"
          defaultValue={filter.q ?? ""}
          maxLength={Q_MAX}
          placeholder="Words in a title or summary"
          className={FIELD}
        />
      </label>
      <label className="flex flex-col gap-1 text-xs font-medium">
        Tool
        <select name="tool" defaultValue={filter.tool ?? ""} className={FIELD}>
          <option value="">Every tool</option>
          {tools.map((t) => (
            <option key={t} value={t}>
              {t}
            </option>
          ))}
        </select>
      </label>
      <label className="flex flex-col gap-1 text-xs font-medium">
        Importance
        <select name="importance" defaultValue={filter.atLeast ?? ""} className={FIELD}>
          <option value="">Any</option>
          {IMPORTANCE.slice(1).map((level) => (
            <option key={level} value={level}>
              {LEVEL_WORDS[level]}
            </option>
          ))}
        </select>
      </label>
      <label className="flex flex-col gap-1 text-xs font-medium">
        Period
        <select name="days" defaultValue={filter.days ? String(filter.days) : ""} className={FIELD}>
          <option value="">Any time</option>
          {PERIODS.map((d) => (
            <option key={d} value={d}>
              Last {d} days
            </option>
          ))}
        </select>
      </label>
      <label className="flex flex-col gap-1 text-xs font-medium">
        Runs
        <select name="scope" defaultValue={filter.scope} className={FIELD}>
          <option value="latest">Latest of each tool</option>
          <option value="all">Every run</option>
        </select>
      </label>
      <label className="flex items-center gap-2 text-xs font-medium">
        <input type="checkbox" name="pinned" value="1" defaultChecked={filter.pinned} />
        Pinned only
      </label>
      <Button type="submit" size="sm">
        Show
      </Button>
      <Link href="/insights" className={`${LINK} text-xs`}>
        Clear
      </Link>
    </form>
  );
}

/** The feed's next page, when there is one. */
export function OlderLink({ filter, cursor }: { filter: FeedFilter; cursor: string | null }) {
  if (!cursor) return null;
  return (
    <p>
      <Link href={filterHref(filter, { cursor })} className={LINK}>
        Older insights
      </Link>
    </p>
  );
}

/** Proposals waiting for a decision, across tools, each with its tool and run. */
export function OpenProposals({
  items,
  more,
  locale,
  decideWith,
}: {
  items: ProposalItem[];
  more: boolean;
  locale: TenantLocale;
  decideWith?: DecideWith;
}) {
  return (
    <section className="space-y-3" aria-labelledby="open-proposals">
      <h2 id="open-proposals" className="text-sm font-semibold">
        Waiting for a decision
      </h2>
      {items.length === 0 ? (
        <p className="text-sm text-muted-foreground">No proposal waits for a decision.</p>
      ) : (
        items.map((p) => (
          <div key={p.id} className="space-y-1">
            <p className="text-xs text-muted-foreground">
              <span className="font-mono">{p.tool_id}</span>
              {" · "}
              <Link href={runHref(p)} className={LINK}>
                Its run
              </Link>
            </p>
            <ProposalCard proposal={p} locale={locale} decideWith={decideWith} />
          </div>
        ))
      )}
      {more ? <p className="text-xs text-muted-foreground">The {items.length} newest are shown.</p> : null}
    </section>
  );
}
