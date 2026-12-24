/** S-02's body (P4-T9c): the search form, the systems found and the request form. A server component but for the form. */
import type { CatalogEntrySummary } from "@dcs/api-client";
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
  Field,
  Input,
  Select,
} from "@dcs/ui";
import Link from "next/link";

import type { RequestResult } from "@/app/(app)/sources/catalog/actions";
import {
  CATEGORIES,
  COVERAGE,
  type CatalogFilter,
  categoryLabel,
  LIMIT,
  offerFor,
  Q_MAX,
} from "@/lib/catalog";

import { RequestConnector } from "./request-connector";

export interface CatalogViewProps {
  filter: CatalogFilter;
  entries: CatalogEntrySummary[];
  request: (name: string) => Promise<RequestResult>;
}

export function CatalogView({ filter, entries, request }: CatalogViewProps) {
  const searched = filter.q !== null || filter.category !== null;
  return (
    <div className="flex flex-col gap-6">
      <form
        method="get"
        action="/sources/catalog"
        role="search"
        aria-label="Search the catalog"
        className="flex flex-wrap items-end gap-3"
      >
        <div className="min-w-64 flex-1">
          <Field label="System" htmlFor="catalog-q">
            <Input
              id="catalog-q"
              name="q"
              type="search"
              defaultValue={filter.q ?? ""}
              maxLength={Q_MAX}
              placeholder="Zoho Books, Tally, Shopify…"
            />
          </Field>
        </div>
        <div className="w-56">
          <Field label="Category" htmlFor="catalog-category">
            <Select id="catalog-category" name="category" defaultValue={filter.category ?? ""}>
              <option value="">Every category</option>
              {Object.entries(CATEGORIES).map(([id, label]) => (
                <option key={id} value={id}>
                  {label}
                </option>
              ))}
            </Select>
          </Field>
        </div>
        <Button type="submit">Search</Button>
        {searched ? (
          <Link href="/sources/catalog" className={buttonVariants({ variant: "ghost" })}>
            Clear
          </Link>
        ) : null}
      </form>

      {entries.length === 0 ? (
        <EmptyState
          title={searched ? "No system matches" : "The catalog is empty"}
          description="Ask for a connector below, or upload the system's exports meanwhile."
        />
      ) : (
        <section aria-label="Systems">
          <p className="mb-3 text-sm text-muted-foreground">
            {entries.length >= LIMIT
              ? `The first ${LIMIT} systems; narrow the search to see others.`
              : `${entries.length} ${entries.length === 1 ? "system" : "systems"}.`}
          </p>
          <ul className="grid gap-4 md:grid-cols-2 lg:grid-cols-3">
            {entries.map((entry) => (
              <EntryCard key={entry.id} entry={entry} />
            ))}
          </ul>
        </section>
      )}

      <Card>
        <CardHeader>
          <CardTitle>Not listed?</CardTitle>
          <CardDescription>
            Tell us the system you use. Until DCS connects to it, upload its exports.
          </CardDescription>
        </CardHeader>
        <CardContent>
          <RequestConnector initial={entries.length === 0 ? (filter.q ?? "") : ""} request={request} />
        </CardContent>
      </Card>
    </div>
  );
}

function EntryCard({ entry }: { entry: CatalogEntrySummary }) {
  const coverage = COVERAGE[entry.coverage];
  const offer = offerFor(entry);
  return (
    <li>
      <article aria-label={entry.display_name} className="h-full">
        <Card className="flex h-full flex-col">
          <CardHeader>
            <CardTitle>{entry.display_name}</CardTitle>
            <CardDescription>{entry.categories.map(categoryLabel).join(" · ")}</CardDescription>
          </CardHeader>
          <CardContent className="mt-auto flex flex-col gap-3">
            <div className="flex flex-wrap gap-2">
              <Badge tone={coverage.tone}>{coverage.label}</Badge>
              {offer.kind === "files" ? null : (
                <Badge tone="primary">{offer.kind === "bridge" ? "DCS Bridge" : "DCS connector"}</Badge>
              )}
              {entry.verified ? null : <Badge>Not yet verified</Badge>}
            </div>
            <Link
              href={offer.href}
              className={buttonVariants({
                variant: offer.kind === "files" ? "outline" : "default",
                size: "sm",
              })}
            >
              {offer.label}
            </Link>
          </CardContent>
        </Card>
      </article>
    </li>
  );
}
