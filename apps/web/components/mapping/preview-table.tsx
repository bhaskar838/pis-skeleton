/**
 * A live dry run's preview (ADR-0073): the sample's rows before (the Bronze columns as read) and after (the target's
 * fields as core would hold them: secret fields as their hint, an employee's personal fields as pseudonyms), with the
 * quarantine codes of rows that would not load.
 */
import type { DryRunPreviewRow } from "@dcs/api-client";
import { Badge, Table, TBody, TD, TH, THead, TR } from "@dcs/ui";

export function previewColumns(rows: readonly DryRunPreviewRow[]): { before: string[]; after: string[] } {
  const before: string[] = [];
  const after: string[] = [];
  for (const r of rows) {
    for (const k of Object.keys(r.before)) if (!before.includes(k)) before.push(k);
    for (const k of Object.keys(r.after)) if (!after.includes(k)) after.push(k);
  }
  return { before, after };
}

function Cell({ value }: { value: string | null | undefined }) {
  return value === null || value === undefined ? <span className="text-muted-foreground">—</span> : <>{value}</>;
}

export function PreviewTable({ rows }: { rows: readonly DryRunPreviewRow[] }) {
  const { before, after } = previewColumns(rows);
  if (rows.length === 0) return <p className="text-sm text-muted-foreground">The dataset has no rows to show.</p>;
  return (
    <div className="overflow-x-auto">
      <Table aria-label="Rows before and after">
        <THead>
          <TR>
            <TH>Row</TH>
            {before.map((c) => (
              <TH key={`b:${c}`} title="As read from the file">
                {c}
              </TH>
            ))}
            {after.map((c) => (
              <TH key={`a:${c}`} title="As the business model would hold it" className="bg-muted">
                → {c}
              </TH>
            ))}
            <TH>Loads</TH>
          </TR>
        </THead>
        <TBody>
          {rows.map((r) => (
            <TR key={r.row_no}>
              <TD>{r.row_no}</TD>
              {before.map((c) => (
                <TD key={`b:${c}`}>
                  <Cell value={r.before[c]} />
                </TD>
              ))}
              {after.map((c) => (
                <TD key={`a:${c}`} className="bg-muted/40">
                  <Cell value={r.after[c]} />
                </TD>
              ))}
              <TD>
                {r.reasons.length === 0 ? (
                  <Badge tone="success">Yes</Badge>
                ) : (
                  <span className="flex flex-wrap gap-1">
                    {r.reasons.map((reason) => (
                      <Badge key={reason} tone="danger">
                        {reason}
                      </Badge>
                    ))}
                  </span>
                )}
              </TD>
            </TR>
          ))}
        </TBody>
      </Table>
    </div>
  );
}
