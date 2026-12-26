"use client";

/**
 * D-03 Mapping Workbench (SPEC §12; ADR-0071 to ADR-0074): one dataset's mapping onto the business model.
 *
 * - the canvas links columns to fields; a field's expression is edited with completions and typed as you write;
 * - a live dry run shows the sample's rows before and after, without saving anything;
 * - saving makes the person's mapping the dataset's next version, a draft that waits for a decision;
 * - a draft (or an auto-accepted version) is accepted or rejected here; accepting replaces the live version;
 * - the pipeline's versions can be rebuilt, or restored and rebuilt.
 *
 * The API decides who may do what; the buttons a role cannot use are not shown.
 */
import type {
  DryRunPreview,
  DslValidateIn,
  DslValidateOut,
  MappingVersion,
  MappingVersionSummary,
  MappingTrialOut,
  TpsSummary,
  WorkbenchColumn,
} from "@dcs/api-client";
import { CBM_ENTITIES, CBM_ENTITY_NAMES, isCbmEntity } from "@dcs/cbm";
import { Badge, Button, Card, CardContent, CardDescription, CardHeader, CardTitle, Field, Notice, Select } from "@dcs/ui";
import Link from "next/link";
import { useMemo, useState, useTransition } from "react";

import type { DecideResult, DryRunResult, ReplayResult, SaveResult, ValidateResult } from "@/app/(app)/studio/mapping/actions";
import {
  actorLabel,
  changed,
  columnExpr,
  confidenceText,
  confidenceTone,
  decisions,
  editable,
  type EditableSpec,
  failedAssertions,
  fieldRows,
  links,
  SOURCE_KEY,
  STATUS_LABEL,
  STATUS_TONE,
  type VersionStatus,
  withExpr,
  withoutField,
  workbenchHref,
} from "@/lib/mapping";

import { DslEditor } from "./dsl-editor";
import { LinkCanvas } from "./link-canvas";
import { PreviewTable } from "./preview-table";

export interface WorkbenchActions {
  validateExpr: (input: DslValidateIn) => Promise<ValidateResult>;
  saveEdit: (datasetId: string, baseVersion: number, spec: EditableSpec) => Promise<SaveResult>;
  dryRun: (datasetId: string, spec: EditableSpec) => Promise<DryRunResult>;
  decide: (datasetId: string, specId: string, decision: "accept" | "reject") => Promise<DecideResult>;
  replay: (tpsVersion: string | null) => Promise<ReplayResult>;
}

export interface WorkbenchProps {
  dataset: { id: string; name: string; row_count: number; columns: WorkbenchColumn[] };
  versions: MappingVersionSummary[];
  live: string | null;
  selected: MappingVersion | null;
  tps: TpsSummary[] | null; // null: the role cannot read the pipeline
  can: { write: boolean; approve: boolean; replay: boolean };
  actions: WorkbenchActions;
}

type Message = { tone: "success" | "danger" | "info" | "warning"; text: string; problems?: string[] };

function fieldInfo(entity: string, field: string): { description: string; needed: boolean } | null {
  if (!isCbmEntity(entity)) return null;
  const info = CBM_ENTITIES[entity].fields[field];
  return info ? { description: info.description, needed: info.needed } : null;
}

export function Workbench({ dataset, versions, live, selected, tps, can, actions }: WorkbenchProps) {
  const base = useMemo(() => editable((selected?.spec as Record<string, unknown> | undefined) ?? {}), [selected]);
  const [spec, setSpec] = useState<EditableSpec>(base);
  const [path, setPath] = useState<string>(SOURCE_KEY);
  const [message, setMessage] = useState<Message>();
  const [trial, setTrial] = useState<{ result: MappingTrialOut; preview: DryRunPreview | null }>();
  const [pending, startTransition] = useTransition();
  const [confirming, setConfirming] = useState<string | null>(null); // a TPS version, or "current"

  const columns = useMemo(() => dataset.columns.map((c) => c.name), [dataset.columns]);
  const rows = useMemo(() => fieldRows(spec), [spec]);
  const linked = useMemo(() => links(spec, columns), [spec, columns]);
  const dirty = changed(spec, base);
  const latest = versions[0]?.version ?? 0;
  const row = rows.find((r) => r.path === path) ?? rows[0];
  const status = selected?.status as VersionStatus | undefined;
  const allowed = status ? decisions(status) : { accept: false, reject: false };
  const target = spec.target_entity;
  const unmapped = isCbmEntity(target)
    ? Object.entries(CBM_ENTITIES[target].fields)
        .filter(([name]) => !(name in spec.fields))
        .sort(([, a], [, b]) => Number(b.needed) - Number(a.needed))
    : [];

  function run(work: () => Promise<Message | undefined>) {
    setMessage(undefined);
    startTransition(async () => setMessage(await work()));
  }

  const check = async (expr: string, at?: number): Promise<DslValidateOut | null> => {
    if (!row) return null;
    const result = await actions.validateExpr({
      dataset_id: dataset.id,
      expr,
      entity: row.entity || null,
      field: row.field,
      unpivot: spec.unpivot ?? null,
      lookups: Object.fromEntries(Object.entries(spec.lookups ?? {}).map(([alias, l]) => [alias, l.dataset_id])),
      at: at ?? null,
    });
    return result.ok ? result.check : null;
  };

  const save = () =>
    run(async () => {
      const result = await actions.saveEdit(dataset.id, latest, spec);
      if (!result.ok) return { tone: "danger", text: result.error, problems: result.problems };
      return { tone: "success", text: `Saved as version ${result.saved.version}, a draft. It is dry-run now, then waits for a decision.` };
    });

  const tryIt = () =>
    run(async () => {
      const result = await actions.dryRun(dataset.id, spec);
      if (!result.ok) {
        setTrial(undefined);
        return { tone: "danger", text: result.error, problems: result.problems };
      }
      setTrial({ result: result.trial, preview: result.preview });
      return undefined;
    });

  const decide = (decision: "accept" | "reject") =>
    run(async () => {
      if (!selected) return undefined;
      const result = await actions.decide(dataset.id, selected.id, decision);
      if (!result.ok) return { tone: "danger", text: result.error };
      if (decision === "reject") return { tone: "success", text: `Version ${result.decided.version} rejected.` };
      const { version, superseded, relinked } = result.decided;
      const loads = superseded
        ? "It replaces the live version, and the business model is rebuilt from this dataset's batch on."
        : "The dataset is loaded into the business model now.";
      const others = relinked ? " The tables that refer to it are loaded again with it." : "";
      return { tone: "success", text: `Version ${version} accepted. ${loads}${others}` };
    });

  const rebuild = (version: string | null) =>
    run(async () => {
      setConfirming(null);
      const result = await actions.replay(version);
      if (!result.ok) return { tone: "danger", text: result.error };
      return {
        tone: "info",
        text: version
          ? `Restoring pipeline version ${version} and rebuilding the business model. You will be told here when it is done.`
          : "Rebuilding the business model from the stored files. You will be told here when it is done.",
      };
    });

  const stored = selected?.dry_run as Record<string, unknown> | null | undefined;
  const failed = trial ? trial.result.problems : failedAssertions(stored);

  return (
    <div className="flex flex-col gap-6">
      {message ? (
        <Notice tone={message.tone}>
          {message.text}
          {message.problems?.length ? (
            <ul className="mt-2 list-disc pl-5">
              {message.problems.map((p) => (
                <li key={p}>{p}</li>
              ))}
            </ul>
          ) : null}
        </Notice>
      ) : null}

      <Card>
        <CardHeader>
          <CardTitle>Version</CardTitle>
          <CardDescription>
            {selected
              ? `Version ${selected.version}, proposed by ${actorLabel(selected.proposed_by)}${selected.id === live ? "; this is the live version" : ""}.`
              : "This dataset has no mapping yet. Choose what it holds, link its columns and save a first version."}
          </CardDescription>
        </CardHeader>
        <CardContent className="flex flex-col gap-3">
          <nav aria-label="Versions" className="flex flex-wrap gap-2">
            {versions.map((v) => (
              <Link
                key={v.id}
                href={workbenchHref(dataset.id, v.version)}
                aria-current={v.id === selected?.id ? "page" : undefined}
                className={`inline-flex items-center gap-2 rounded-full border px-3 py-1 text-sm ${v.id === selected?.id ? "border-primary" : "border-border hover:bg-muted"}`}
              >
                v{v.version}
                <Badge tone={STATUS_TONE[v.status as VersionStatus]}>{STATUS_LABEL[v.status as VersionStatus]}</Badge>
                {v.id === live ? <Badge tone="primary">Live</Badge> : null}
              </Link>
            ))}
          </nav>
          {selected && (can.approve && (allowed.accept || allowed.reject)) ? (
            <div className="flex flex-wrap items-center gap-2">
              {allowed.accept ? (
                <Button onClick={() => decide("accept")} disabled={pending || dirty}>
                  Accept version {selected.version}
                </Button>
              ) : null}
              {allowed.reject ? (
                <Button variant="outline" onClick={() => decide("reject")} disabled={pending || dirty}>
                  Reject
                </Button>
              ) : null}
              {dirty ? <span className="text-sm text-muted-foreground">Save or discard your changes before deciding.</span> : null}
            </div>
          ) : null}
        </CardContent>
      </Card>

      <Card>
        <CardHeader>
          <CardTitle>Links</CardTitle>
          <CardDescription>
            Drag a column onto a field to fill it from that column, or select a field to write its expression.
          </CardDescription>
        </CardHeader>
        <CardContent className="flex flex-col gap-4">
          <div className="flex flex-wrap items-end gap-3">
            <Field label="What each row is" htmlFor="target-entity">
              <Select
                id="target-entity"
                value={target}
                disabled={!can.write || pending}
                onChange={(e) => setSpec({ ...spec, target_entity: e.target.value })}
              >
                <option value="">Choose…</option>
                {CBM_ENTITY_NAMES.map((name) => (
                  <option key={name} value={name}>
                    {CBM_ENTITIES[name].label}
                  </option>
                ))}
              </Select>
            </Field>
            {can.write && unmapped.length ? (
              <Field label="Add a field" htmlFor="add-field">
                <Select
                  id="add-field"
                  value=""
                  disabled={pending}
                  onChange={(e) => {
                    if (!e.target.value) return;
                    setSpec(withExpr(spec, e.target.value, ""));
                    setPath(e.target.value);
                  }}
                >
                  <option value="">Choose…</option>
                  {unmapped.map(([name, info]) => (
                    <option key={name} value={name}>
                      {name}
                      {info.needed ? " (commonly needed)" : ""}
                    </option>
                  ))}
                </Select>
              </Field>
            ) : null}
          </div>
          <div className="grid gap-4 lg:grid-cols-[minmax(0,3fr)_minmax(0,2fr)]">
            <LinkCanvas
              columns={columns}
              rows={rows}
              links={linked}
              selected={row?.path ?? null}
              target={target}
              readOnly={!can.write}
              onSelect={setPath}
              onLink={(column, to) => {
                setSpec(withExpr(spec, to, columnExpr(column)));
                setPath(to);
              }}
            />
            {row ? (
              <section aria-label="Expression" className="flex flex-col gap-2">
                <div className="flex items-center justify-between gap-2">
                  <h3 className="font-medium">{row.path === SOURCE_KEY ? "Source key" : row.path}</h3>
                  <Badge tone={confidenceTone(row.confidence)}>{confidenceText(row.confidence)}</Badge>
                </div>
                <p className="text-sm text-muted-foreground">
                  {row.path === SOURCE_KEY
                    ? "What identifies a row in the source, as text: the same row always gives the same key."
                    : (fieldInfo(row.entity, row.field)?.description ?? "A value kept with the record.")}
                  {row.decidedBy ? ` Decided by ${actorLabel(row.decidedBy)}.` : ""}
                </p>
                <DslEditor
                  key={`${selected?.id ?? "new"}:${row.path}`}
                  value={row.expr}
                  label={`Expression for ${row.path}`}
                  readOnly={!can.write}
                  check={check}
                  onChange={(expr) => setSpec((s) => withExpr(s, row.path, expr))}
                />
                {can.write && row.path !== SOURCE_KEY ? (
                  <div>
                    <Button
                      variant="ghost"
                      size="sm"
                      onClick={() => {
                        setSpec(withoutField(spec, row.path));
                        setPath(SOURCE_KEY);
                      }}
                    >
                      Remove this field
                    </Button>
                  </div>
                ) : null}
              </section>
            ) : null}
          </div>
          {can.write ? (
            <div className="flex flex-wrap items-center gap-2">
              <Button onClick={tryIt} disabled={pending || !target}>
                {pending ? "Working…" : "Dry run"}
              </Button>
              <Button variant="outline" onClick={save} disabled={pending || !dirty || !target}>
                Save as a new version
              </Button>
              {dirty ? (
                <Button variant="ghost" onClick={() => setSpec(base)} disabled={pending}>
                  Discard changes
                </Button>
              ) : null}
            </div>
          ) : null}
        </CardContent>
      </Card>

      <Card>
        <CardHeader>
          <CardTitle>Dry run</CardTitle>
          <CardDescription>
            {trial
              ? `Your mapping over the first ${trial.result.sample_rows.toLocaleString()} rows: ${trial.result.passed ? "it passes" : "it does not pass yet"}. Nothing was saved.`
              : stored
                ? `Version ${selected?.version} over the first rows: ${stored.passed === true ? "it passed" : "it did not pass"}.`
                : "Run the mapping over the dataset's first rows to see what would load."}
          </CardDescription>
        </CardHeader>
        <CardContent className="flex flex-col gap-3">
          {failed.length ? (
            <ul className="list-disc pl-5 text-sm">
              {failed.map((f) => (
                <li key={f}>{f}</li>
              ))}
            </ul>
          ) : null}
          {trial?.preview ? <PreviewTable rows={trial.preview.rows} /> : null}
          {trial && !trial.preview ? <p className="text-sm text-muted-foreground">The rows could not be shown just now.</p> : null}
        </CardContent>
      </Card>

      {tps ? (
        <Card>
          <CardHeader>
            <CardTitle>Pipeline history</CardTitle>
            <CardDescription>
              Each accepted mapping makes a new pipeline version. Rebuilding replays the stored files with a version, so
              the business model shows exactly what it computes.
            </CardDescription>
          </CardHeader>
          <CardContent>
            {tps.length === 0 ? <p className="text-sm text-muted-foreground">No pipeline version yet: the first accepted mapping makes one.</p> : null}
            <ul className="flex flex-col divide-y divide-border">
              {tps.map((v) => {
                const key = v.is_current ? "current" : v.version;
                return (
                  <li key={v.version} className="flex flex-wrap items-center justify-between gap-2 py-2 text-sm">
                    <span className="flex items-center gap-2">
                      <span className="font-medium">{v.version}</span>
                      {v.is_current ? <Badge tone="primary">Current</Badge> : null}
                      <span className="text-muted-foreground">
                        {v.datasets} dataset{v.datasets === 1 ? "" : "s"} · {v.reason} · {actorLabel(v.created_by)}
                      </span>
                    </span>
                    {can.replay ? (
                      confirming === key ? (
                        <span className="flex items-center gap-2">
                          <span>{v.is_current ? "Rebuild the business model now?" : `Make ${v.version} current and rebuild?`}</span>
                          <Button size="sm" onClick={() => rebuild(v.is_current ? null : v.version)} disabled={pending}>
                            Yes
                          </Button>
                          <Button size="sm" variant="ghost" onClick={() => setConfirming(null)}>
                            No
                          </Button>
                        </span>
                      ) : (
                        <Button size="sm" variant="outline" onClick={() => setConfirming(key)} disabled={pending}>
                          {v.is_current ? "Rebuild" : "Restore and rebuild"}
                        </Button>
                      )
                    ) : null}
                  </li>
                );
              })}
            </ul>
          </CardContent>
        </Card>
      ) : null}
    </div>
  );
}
