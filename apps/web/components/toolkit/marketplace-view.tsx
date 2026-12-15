/**
 * T-02 marketplace (SPEC §9.2 T-02, P3-T9b2): every tool offered, searched and filtered by category, each with where
 * it stands for this organisation (its toolkit, else the latest assessment) and its price. Rendered on the server: the
 * search is a plain GET form and the categories are links. A tool's name and description are text, never HTML.
 */
import type { OfferedToolList, RecommendationItem, ToolActivation } from "@dcs/api-client";
import { Badge, Button, Card, CardContent, CardDescription, CardHeader, CardTitle, EmptyState, Input } from "@dcs/ui";
import Link from "next/link";
import type { ReactNode } from "react";

import {
  categoryLabel,
  type Filters,
  kindLabel,
  MARKET,
  marketHref,
  outputsText,
  priceText,
  QUERY_MAX,
  standing,
  toolHref,
} from "@/lib/marketplace";

export interface MarketplaceViewProps {
  list: OfferedToolList;
  filters: Filters;
  items: RecommendationItem[];
  activations: ToolActivation[];
  addonsFree: boolean;
}

export function MarketplaceView({ list, filters, items, activations, addonsFree }: MarketplaceViewProps) {
  const byTool = new Map(items.map((i) => [i.tool_id, i]));
  const mine = new Map(activations.map((a) => [a.tool_id, a]));
  const total = list.categories.reduce((n, c) => n + c.count, 0);
  const top = filters.category?.split(".")[0] ?? null;
  return (
    <div className="space-y-6">
      <form className="flex flex-wrap items-end gap-2" method="get" action={MARKET} role="search">
        <Input
          name="q"
          defaultValue={filters.q}
          placeholder="Words in a tool's name or description"
          className="w-96 max-w-full"
          aria-label="Search tools"
          maxLength={QUERY_MAX}
        />
        {filters.category ? <input type="hidden" name="category" value={filters.category} /> : null}
        <Button type="submit">Search</Button>
        {filters.q || filters.category ? (
          <Button asChild variant="ghost">
            <Link href={MARKET}>Clear</Link>
          </Button>
        ) : null}
      </form>

      <nav aria-label="Categories" className="flex flex-wrap gap-2 text-sm">
        <CategoryLink href={marketHref({ q: filters.q, category: null })} current={top === null}>
          All ({total})
        </CategoryLink>
        {list.categories.map((c) => (
          <CategoryLink
            key={c.category}
            href={marketHref({ q: filters.q, category: c.category })}
            current={top === c.category}
          >
            {categoryLabel(c.category)} ({c.count})
          </CategoryLink>
        ))}
      </nav>

      {list.items.length === 0 ? (
        <EmptyState
          title="No tools match"
          description={total === 0 ? "No tools are offered yet." : "Try other words, or another category."}
          action={
            total > 0 ? (
              <Button asChild variant="outline">
                <Link href={MARKET}>Show every tool</Link>
              </Button>
            ) : undefined
          }
        />
      ) : (
        <>
          <p className="text-sm text-muted-foreground" aria-live="polite">
            {list.items.length === 1 ? "1 tool" : `${list.items.length} tools`}
            {filters.category ? ` in ${categoryLabel(filters.category)}` : ""}
            {filters.q ? ` matching “${filters.q}”` : ""}
          </p>
          <div className="grid gap-4 md:grid-cols-2 xl:grid-cols-3">
            {list.items.map((tool) => {
              const where = standing(byTool.get(tool.id), mine.get(tool.id));
              return (
                <Card key={tool.id} role="article" aria-label={tool.name}>
                  <CardHeader>
                    <div className="flex items-start justify-between gap-2">
                      <CardTitle>
                        <Link href={toolHref(tool.id)} className="hover:underline">
                          {tool.name}
                        </Link>
                      </CardTitle>
                      <Badge tone={where.tone}>{where.label}</Badge>
                    </div>
                    <CardDescription>
                      {categoryLabel(tool.category)} · {kindLabel(tool.kind)} · version {tool.version}
                    </CardDescription>
                  </CardHeader>
                  <CardContent className="space-y-2 text-sm">
                    <p>{tool.description}</p>
                    {tool.outputs.length > 0 ? (
                      <p className="text-muted-foreground">Shows {outputsText(tool.outputs).toLowerCase()}.</p>
                    ) : null}
                    <p className="text-muted-foreground">
                      {priceText(tool.addon_price, addonsFree)}
                      {tool.primary_eligible ? " · can be one of your plan's primary tools" : ""}
                    </p>
                  </CardContent>
                </Card>
              );
            })}
          </div>
        </>
      )}
    </div>
  );
}

function CategoryLink({ href, current, children }: { href: string; current: boolean; children: ReactNode }) {
  return (
    <Link
      href={href}
      aria-current={current ? "page" : undefined}
      className={
        current
          ? "rounded-full bg-primary px-3 py-1 text-primary-foreground"
          : "rounded-full border border-border px-3 py-1 hover:bg-muted"
      }
    >
      {children}
    </Link>
  );
}
