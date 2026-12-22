"use client";

/**
 * O-02 "What do you use?" (P4-T9b, ADR-0145): search the catalog (a category chip or words), add what is found or type
 * what is not listed, say which tools run on a computer at the premises, then send the list for the plan. Only files?
 * The upload centre is a link away.
 */
import type { CatalogEntrySummary } from "@dcs/api-client";
import { Badge, Button, Card, CardContent, CardHeader, CardTitle, Field, Input, Notice } from "@dcs/ui";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { useState, useTransition } from "react";

import type { PlanResult, SearchResult } from "@/app/(app)/onboarding/actions";
import { COVERAGE, categoryLabel } from "@/lib/catalog";
import {
  type AddResult,
  addPicked,
  addTyped,
  CHIPS,
  MAX_TOOLS,
  monogram,
  NAME_MAX,
  type ToolDraft,
} from "@/lib/plan";

export interface ToolPickerProps {
  initial: ToolDraft[];
  search: (q: string, category: string | null) => Promise<SearchResult>;
  save: (tools: ToolDraft[]) => Promise<PlanResult>;
  canEdit: boolean;
}

function Mark({ name }: { name: string }) {
  return (
    <span
      aria-hidden
      className="flex h-9 w-9 shrink-0 items-center justify-center rounded-md bg-muted text-xs font-semibold text-muted-foreground"
    >
      {monogram(name)}
    </span>
  );
}

export function ToolPicker({ initial, search, save, canEdit }: ToolPickerProps) {
  const router = useRouter();
  const [tools, setTools] = useState<ToolDraft[]>(initial);
  const [q, setQ] = useState("");
  const [category, setCategory] = useState<string | null>(null);
  const [found, setFound] = useState<CatalogEntrySummary[] | null>(null);
  const [typed, setTyped] = useState("");
  const [error, setError] = useState<string>();
  const [searching, startSearch] = useTransition();
  const [saving, startSave] = useTransition();

  function run(text: string, cat: string | null) {
    setError(undefined);
    startSearch(async () => {
      const result = await search(text, cat);
      if (!result.ok) setError(result.error);
      else setFound(result.entries);
    });
  }

  function apply(result: AddResult) {
    if (!result.ok) setError(result.error);
    else {
      setError(undefined);
      setTools(result.tools);
    }
    return result.ok;
  }

  const listed = new Set(tools.map((t) => t.catalog_id).filter(Boolean));

  return (
    <div className="grid gap-6 lg:grid-cols-[1fr_22rem]">
      <div className="flex flex-col gap-4">
        <form
          role="search"
          aria-label="Search the catalog"
          className="flex flex-wrap items-end gap-3"
          onSubmit={(e) => {
            e.preventDefault();
            run(q, category);
          }}
        >
          <div className="min-w-64 flex-1">
            <Field label="Find a tool" htmlFor="tool-q">
              <Input
                id="tool-q"
                type="search"
                value={q}
                maxLength={100}
                onChange={(e) => setQ(e.target.value)}
                placeholder="Zoho Books, Shopify, Tally…"
              />
            </Field>
          </div>
          <Button type="submit" disabled={searching}>
            {searching ? "Searching…" : "Search"}
          </Button>
        </form>
        <div role="group" aria-label="Categories" className="flex flex-wrap gap-2">
          {CHIPS.map((c) => (
            <Button
              key={c}
              type="button"
              size="sm"
              variant={category === c ? "default" : "outline"}
              aria-pressed={category === c}
              onClick={() => {
                const next = category === c ? null : c;
                setCategory(next);
                run(q, next);
              }}
            >
              {categoryLabel(c)}
            </Button>
          ))}
        </div>

        {found === null ? null : found.length === 0 ? (
          <p className="text-sm text-muted-foreground">
            Nothing matches. Type its name below as a tool we do not list.
          </p>
        ) : (
          <ul aria-label="Found" className="flex flex-col divide-y rounded-md border">
            {found.map((entry) => (
              <li key={entry.id} className="flex items-center gap-3 p-3">
                <Mark name={entry.display_name} />
                <div className="min-w-0 flex-1">
                  <p className="font-medium">{entry.display_name}</p>
                  <p className="text-xs text-muted-foreground">
                    {entry.categories.map(categoryLabel).join(" · ")} · {COVERAGE[entry.coverage].label}
                  </p>
                </div>
                <Button
                  size="sm"
                  variant="outline"
                  disabled={!canEdit || listed.has(entry.id)}
                  aria-label={`Add ${entry.display_name}`}
                  onClick={() => apply(addPicked(tools, entry))}
                >
                  {listed.has(entry.id) ? "Added" : "Add"}
                </Button>
              </li>
            ))}
          </ul>
        )}

        <form
          aria-label="Not listed"
          className="flex flex-wrap items-end gap-3"
          onSubmit={(e) => {
            e.preventDefault();
            if (apply(addTyped(tools, typed))) setTyped("");
          }}
        >
          <div className="min-w-64 flex-1">
            <Field label="Not listed? Type its name" htmlFor="tool-typed">
              <Input
                id="tool-typed"
                value={typed}
                maxLength={NAME_MAX}
                onChange={(e) => setTyped(e.target.value)}
                disabled={!canEdit}
              />
            </Field>
          </div>
          <Button type="submit" variant="outline" disabled={!canEdit}>
            Add it
          </Button>
        </form>
        {error ? <Notice tone="danger">{error}</Notice> : null}
      </div>

      <Card className="h-fit">
        <CardHeader>
          <CardTitle>
            Your tools ({tools.length} of at most {MAX_TOOLS})
          </CardTitle>
        </CardHeader>
        <CardContent className="flex flex-col gap-4">
          {tools.length === 0 ? (
            <p className="text-sm text-muted-foreground">Add the apps and software your business runs on.</p>
          ) : (
            <ul aria-label="Your tools" className="flex flex-col gap-3">
              {tools.map((t, i) => (
                <li key={`${t.catalog_id ?? "typed"}:${t.name}`} className="flex items-start gap-3">
                  <Mark name={t.name} />
                  <div className="min-w-0 flex-1">
                    <p className="font-medium">{t.name}</p>
                    {t.catalog_id ? null : <Badge>Not listed</Badge>}
                    {t.ask ? (
                      <label className="mt-1 flex items-center gap-2 text-xs text-muted-foreground">
                        <input
                          type="checkbox"
                          checked={t.desktop}
                          disabled={!canEdit}
                          onChange={(e) =>
                            setTools(tools.map((x, j) => (j === i ? { ...x, desktop: e.target.checked } : x)))
                          }
                        />
                        Desktop or legacy: it runs on a computer at our premises
                      </label>
                    ) : null}
                  </div>
                  <Button
                    size="sm"
                    variant="ghost"
                    aria-label={`Remove ${t.name}`}
                    disabled={!canEdit}
                    onClick={() => setTools(tools.filter((_, j) => j !== i))}
                  >
                    Remove
                  </Button>
                </li>
              ))}
            </ul>
          )}
          <Button
            disabled={!canEdit || saving || tools.length === 0}
            onClick={() => {
              setError(undefined);
              startSave(async () => {
                const result = await save(tools);
                if (!result.ok) setError(result.error);
                else router.push("/onboarding/plan");
              });
            }}
          >
            {saving ? "Planning…" : "Make my plan"}
          </Button>
          <p className="text-sm text-muted-foreground">
            Only spreadsheets or exports?{" "}
            <Link href="/sources/upload" className="text-primary underline-offset-4 hover:underline">
              Upload files instead
            </Link>
          </p>
          {canEdit ? null : (
            <Notice tone="info">Only people who manage data sources can change the list.</Notice>
          )}
        </CardContent>
      </Card>
    </div>
  );
}
