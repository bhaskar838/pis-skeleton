/**
 * D-02 profile (ADR-0021, ADR-0052, ADR-0053): per column the inferred type and its format, what it holds and
 * whether it is personal data, how many values are missing, an approximate distinct count, the range and the most
 * frequent values; for the table, its keys, the history its dates span and its links to other tables (ADR-0054).
 * Types are first-pass hints; the data itself stays as received.
 */
import Link from "next/link";

import type { CandidateKey, ColumnProfile, DatasetLink, DatasetProfile, TemporalSummary } from "@dcs/api-client";
import { Badge, formatNumber, Notice, Table, TBody, TD, TH, THead, TR } from "@dcs/ui";

import { formatPattern, grainLabel, percent, piiBadge, semanticLabel, typeLabel } from "@/lib/ingest";

function text(stats: Record<string, unknown>, key: string): string | undefined {
  const v = stats[key];
  return typeof v === "string" ? v : undefined;
}

function whole(stats: Record<string, unknown>, key: string): number | undefined {
  const v = stats[key];
  return typeof v === "number" && Number.isFinite(v) ? v : undefined;
}

const SHOWN_VALUES = 3;

/** "2024-01-05" or "2024-01-05T10:30:00" → "5 Jan 2024". */
export function day(iso: string): string {
  const d = new Date(`${iso.slice(0, 10)}T00:00:00Z`);
  return Number.isNaN(d.getTime()) ? iso : new Intl.DateTimeFormat("en-GB", { dateStyle: "medium", timeZone: "UTC" }).format(d);
}

/** "Member ID", or "Member ID + Visit month": a key in the file's own headers. */
export function keyText(key: CandidateKey, columns: ColumnProfile[]): string {
  const header = (name: string) => columns.find((c) => c.name === name)?.original_name ?? name;
  return key.columns.map(header).join(" + ");
}

/** "1 Jan 2024 – 31 Mar 2024, daily, by Joined". */
export function historyText(temporal: TemporalSummary, columns: ColumnProfile[]): string | undefined {
  if (!temporal.event_time || !temporal.first || !temporal.last) return undefined;
  const header = columns.find((c) => c.name === temporal.event_time)?.original_name ?? temporal.event_time;
  const span = temporal.first.slice(0, 10) === temporal.last.slice(0, 10) ? day(temporal.first) : `${day(temporal.first)} – ${day(temporal.last)}`;
  const grain = grainLabel(temporal.granularity);
  return [span, grain, `by ${header}`].filter(Boolean).join(", ");
}

/** "Cust Code → Customers · Customer Code (100 %)": this table's column in the other's key, or the other way. */
export function linkText(link: DatasetLink, columns: ColumnProfile[]): { mine: string; arrow: string; theirs: string } {
  const mine = columns.find((c) => c.name === link.column)?.original_name ?? link.column;
  const share = `${Math.round(link.containment * 100)} %`;
  return {
    mine,
    arrow: link.direction === "references" ? "→" : "←",
    theirs: `${link.other_dataset_name} · ${link.other_column_label} (${share})`,
  };
}

/** The most frequent values with their counts: the first few as text, all of them as a tooltip. */
export function frequentValues(column: Pick<ColumnProfile, "stats">): { text: string; title: string } | undefined {
  const top = column.stats.top_values;
  if (!Array.isArray(top)) return undefined;
  const items = top.flatMap((t: unknown) => {
    if (typeof t !== "object" || t === null) return [];
    const { value, count } = t as { value?: unknown; count?: unknown };
    return typeof value === "string" && typeof count === "number" ? [`${value} (${formatNumber(count)})`] : [];
  });
  if (items.length === 0) return undefined;
  const more = items.length > SHOWN_VALUES ? ", …" : "";
  return { text: items.slice(0, SHOWN_VALUES).join(", ") + more, title: items.join("\n") };
}

/** "12 Jan 2024 – 3 Mar 2024", or the length of text values. */
export function columnRange(column: Pick<ColumnProfile, "stats">): string | undefined {
  const min = text(column.stats, "min");
  const max = text(column.stats, "max");
  if (min !== undefined && max !== undefined) return min === max ? min : `${min} – ${max}`;
  const shortest = whole(column.stats, "min_length");
  const longest = whole(column.stats, "max_length");
  if (shortest === undefined || longest === undefined) return undefined;
  const unit = longest === 1 ? "character" : "characters";
  return shortest === longest ? `${formatNumber(longest)} ${unit}` : `${formatNumber(shortest)}–${formatNumber(longest)} characters`;
}

function TypeCell({ column }: { column: ColumnProfile }) {
  const pattern = formatPattern(text(column.stats, "format"));
  const scale = whole(column.stats, "scale");
  const currency = text(column.stats, "currency");
  const semantic = column.stats.semantic as { type?: unknown } | undefined;
  return (
    <div className="flex flex-col gap-0.5">
      <span>
        <Badge tone={column.inferred_type === "text" || column.inferred_type === "empty" ? "neutral" : "primary"}>
          {typeLabel(column.inferred_type)}
        </Badge>
      </span>
      {typeof semantic?.type === "string" ? (
        <span className="text-xs text-muted-foreground">{semanticLabel(semantic.type)}</span>
      ) : null}
      {pattern ? <span className="text-xs text-muted-foreground">{pattern}</span> : null}
      {column.inferred_type === "decimal" && scale !== undefined ? (
        <span className="text-xs text-muted-foreground">up to {scale} decimal places</span>
      ) : null}
      {column.inferred_type === "amount" && currency ? (
        <span className="text-xs text-muted-foreground">in {currency}</span>
      ) : null}
      {column.stats.ambiguous === true ? (
        <span className="text-xs text-warning">Every value also fits month-first. Read as day-first.</span>
      ) : null}
    </div>
  );
}

function PiiCell({ column }: { column: ColumnProfile }) {
  const badge = piiBadge(column.stats.pii);
  return badge ? (
    <span className="mt-0.5 block">
      <Badge tone={badge.tone}>{badge.label}</Badge>
    </span>
  ) : null;
}

function DatasetFacts({ profile }: { profile: DatasetProfile }) {
  const keys = profile.keys ?? [];
  const links = profile.links ?? [];
  const history = profile.temporal ? historyText(profile.temporal, profile.columns) : undefined;
  if (keys.length === 0 && links.length === 0 && !history) return null;
  return (
    <dl className="grid grid-cols-[auto_1fr] gap-x-3 gap-y-1 text-sm">
      {keys.length > 0 ? (
        <>
          <dt className="text-muted-foreground">{keys.length === 1 ? "Key" : "Keys"}</dt>
          <dd>{keys.map((k) => keyText(k, profile.columns)).join("; ")}</dd>
        </>
      ) : null}
      {history ? (
        <>
          <dt className="text-muted-foreground">History</dt>
          <dd>{history}</dd>
        </>
      ) : null}
      {links.length > 0 ? (
        <>
          <dt className="text-muted-foreground" title="Columns whose values are (nearly) all values of a key">
            Links
          </dt>
          <dd>
            <ul className="flex flex-col gap-0.5">
              {links.map((link) => {
                const t = linkText(link, profile.columns);
                return (
                  <li key={`${link.direction}:${link.column}:${link.other_dataset_id}:${link.other_column}`}>
                    {t.mine} {t.arrow}{" "}
                    <Link href={`/studio/datasets/${link.other_dataset_id}`} className="text-primary hover:underline">
                      {t.theirs}
                    </Link>
                  </li>
                );
              })}
            </ul>
          </dd>
        </>
      ) : null}
    </dl>
  );
}

function FrequentCell({ column }: { column: ColumnProfile }) {
  const frequent = frequentValues(column);
  return (
    <TD className="max-w-xs truncate" title={frequent?.title}>
      {frequent?.text ?? <span className="text-muted-foreground">—</span>}
    </TD>
  );
}

export function ProfilePanel({ profile }: { profile: DatasetProfile }) {
  if (profile.status === "pending") {
    return <Notice>The profile is not ready yet. Column types and counts appear here when it is.</Notice>;
  }
  const over = profile.scanned_rows ?? profile.row_count;
  return (
    <div className="flex flex-col gap-3">
      {profile.sampled ? (
        <Notice>
          {`Based on the first ${formatNumber(over)} of ${formatNumber(profile.row_count)} rows: this table is larger than we read in full for a profile.`}
        </Notice>
      ) : null}
      <DatasetFacts profile={profile} />
      <Table aria-label="Column profile">
        <THead>
          <TR>
            <TH>Column</TH>
            <TH>Type</TH>
            <TH className="text-right">Missing</TH>
            <TH className="text-right">Distinct (approx.)</TH>
            <TH>Range</TH>
            <TH>Most frequent</TH>
          </TR>
        </THead>
        <TBody>
          {profile.columns.map((c) => (
            <TR key={c.ordinal}>
              <TD className="max-w-xs">
                <span className="block truncate font-medium" title={c.original_name ?? c.name}>
                  {c.original_name ?? c.name}
                </span>
                {c.original_name && c.original_name !== c.name ? (
                  <span className="block truncate text-xs text-muted-foreground">stored as {c.name}</span>
                ) : null}
                <PiiCell column={c} />
              </TD>
              <TD>
                <TypeCell column={c} />
              </TD>
              <TD className="whitespace-nowrap text-right tabular-nums">
                {formatNumber(c.null_count)} <span className="text-muted-foreground">({percent(c.null_count, over)})</span>
              </TD>
              <TD className="text-right tabular-nums">{c.distinct_count === null ? "—" : `~${formatNumber(c.distinct_count)}`}</TD>
              <TD className="max-w-xs truncate" title={columnRange(c)}>
                {columnRange(c) ?? <span className="text-muted-foreground">—</span>}
              </TD>
              <FrequentCell column={c} />
            </TR>
          ))}
        </TBody>
      </Table>
    </div>
  );
}
