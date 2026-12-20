"use client";

/**
 * T-04's actions (P3-T9c2): run a tool now, with a form drawn from its `params_schema` (or its parameters as JSON
 * when the schema is not a plain one), then open the run's page; pause or resume it; and set its schedule (P3-T7d3,
 * ADR-0103 §5): the tool's own, the organisation's (built from a few choices, or a cron), or none. The API decides;
 * its words are shown as they are. A schema's titles and descriptions are the tool's words: text only.
 */
import type { ToolSchedule, ToolScheduleChange } from "@dcs/api-client";
import { Button, Input, Label, Notice, Select } from "@dcs/ui";
import { useRouter } from "next/navigation";
import { type FormEvent, useState, useTransition } from "react";

import type { RunResult } from "@/app/(app)/toolkit/mine/actions";
import type { ActionResult } from "@/app/(app)/toolkit/recommendation/actions";
import {
  cronText,
  defaultParams,
  draftOf,
  paramFields,
  type ParamField,
  parseParams,
  readParams,
  REPEATS,
  type Repeat,
  type ScheduleDraft,
  scheduleChange,
  type Values,
  WEEKDAYS,
} from "@/lib/mytools";

type Run = (toolId: string, params: Record<string, unknown>, key: string) => Promise<RunResult>;

function initial(fields: ParamField[]): Values {
  return Object.fromEntries(fields.map((f) => [f.name, f.defaultValue ?? (f.kind === "boolean" ? false : "")]));
}

export function RunNow({ toolId, name, schema, run }: { toolId: string; name: string; schema: unknown; run: Run }) {
  const router = useRouter();
  const { fields, simple } = paramFields(schema);
  const asks = !simple || fields.length > 0;
  const [open, setOpen] = useState(false);
  const [values, setValues] = useState<Values>(() => initial(fields));
  const [json, setJson] = useState(() => JSON.stringify(defaultParams(schema), null, 2));
  const [errors, setErrors] = useState<Record<string, string>>({});
  const [failure, setFailure] = useState<string | null>(null);
  const [key, setKey] = useState(() => crypto.randomUUID());
  const [pending, startTransition] = useTransition();

  function start(params: Record<string, unknown>) {
    setFailure(null);
    startTransition(async () => {
      const result = await run(toolId, params, key);
      if (result.ok) {
        router.push(result.href);
      } else {
        setFailure(result.error);
        setKey(crypto.randomUUID()); // a refused run started nothing: the next try is a new one
      }
    });
  }

  function submit(e: FormEvent) {
    e.preventDefault();
    if (!simple) {
      const parsed = parseParams(json);
      setErrors("error" in parsed ? { json: parsed.error } : {});
      if (!("error" in parsed)) start(parsed.params);
      return;
    }
    const read = readParams(fields, values);
    setErrors(read.errors);
    if (Object.keys(read.errors).length === 0) start(read.params);
  }

  if (!asks) {
    return (
      <div className="space-y-2">
        <Button size="sm" disabled={pending} onClick={() => start({})}>
          {pending ? "Starting…" : "Run now"}
        </Button>
        {failure ? <Notice tone="danger">{failure}</Notice> : null}
      </div>
    );
  }
  if (!open) {
    return (
      <Button size="sm" onClick={() => setOpen(true)}>
        Run now…
      </Button>
    );
  }
  return (
    <form onSubmit={submit} className="space-y-3 rounded-md border border-border p-3" aria-label={`Run ${name}`} noValidate>
      {simple ? (
        fields.map((f) => (
          <FieldInput
            key={f.name}
            id={`${toolId}-${f.name}`}
            field={f}
            value={values[f.name]}
            error={errors[f.name]}
            onChange={(v) => setValues((old) => ({ ...old, [f.name]: v }))}
          />
        ))
      ) : (
        <div className="space-y-1">
          <Label htmlFor={`${toolId}-json`}>Parameters (JSON)</Label>
          <textarea
            id={`${toolId}-json`}
            className="min-h-32 w-full rounded-md border border-border bg-background p-2 font-mono text-xs"
            value={json}
            onChange={(e) => setJson(e.target.value)}
            aria-invalid={errors.json ? true : undefined}
            aria-describedby={errors.json ? `${toolId}-json-error` : undefined}
          />
          {errors.json ? (
            <p id={`${toolId}-json-error`} className="text-xs text-destructive">
              {errors.json}
            </p>
          ) : null}
        </div>
      )}
      <div className="flex gap-2">
        <Button type="submit" size="sm" disabled={pending}>
          {pending ? "Starting…" : "Run"}
        </Button>
        <Button type="button" size="sm" variant="ghost" onClick={() => setOpen(false)}>
          Cancel
        </Button>
      </div>
      {failure ? <Notice tone="danger">{failure}</Notice> : null}
    </form>
  );
}

export function FieldInput({
  id,
  field,
  value,
  error,
  onChange,
}: {
  id: string;
  field: ParamField;
  value: string | boolean | undefined;
  error: string | undefined;
  onChange: (value: string | boolean) => void;
}) {
  const described = [field.description ? `${id}-help` : null, error ? `${id}-error` : null].filter(Boolean).join(" ");
  const common = {
    id,
    "aria-invalid": error ? true : undefined,
    "aria-describedby": described || undefined,
  } as const;
  return (
    <div className="space-y-1">
      {field.kind === "boolean" ? (
        <div className="flex items-center gap-2">
          <input {...common} type="checkbox" checked={value === true} onChange={(e) => onChange(e.target.checked)} />
          <Label htmlFor={id}>{field.label}</Label>
        </div>
      ) : (
        <>
          <Label htmlFor={id}>
            {field.label}
            {field.required ? " (required)" : ""}
          </Label>
          {field.kind === "select" ? (
            <Select {...common} value={typeof value === "string" ? value : ""} onChange={(e) => onChange(e.target.value)}>
              {field.required ? null : <option value="">—</option>}
              {field.options.map((o) => (
                <option key={o} value={o}>
                  {o}
                </option>
              ))}
            </Select>
          ) : (
            <Input
              {...common}
              type={field.kind === "date" ? "date" : field.kind === "text" ? "text" : "number"}
              inputMode={field.kind === "integer" ? "numeric" : field.kind === "number" ? "decimal" : undefined}
              min={field.min ?? undefined}
              max={field.max ?? undefined}
              step={field.kind === "integer" ? 1 : field.kind === "number" ? "any" : undefined}
              maxLength={field.maxLength ?? undefined}
              value={typeof value === "string" ? value : ""}
              onChange={(e) => onChange(e.target.value)}
            />
          )}
        </>
      )}
      {field.description ? (
        <p id={`${id}-help`} className="text-xs text-muted-foreground">
          {field.description}
        </p>
      ) : null}
      {error ? (
        <p id={`${id}-error`} className="text-xs text-destructive">
          {error}
        </p>
      ) : null}
    </div>
  );
}

export function PauseToggle({
  toolId,
  status,
  setStatus,
}: {
  toolId: string;
  status: "active" | "paused";
  setStatus: (toolId: string, status: "active" | "paused") => Promise<ActionResult>;
}) {
  const [message, setMessage] = useState<ActionResult | null>(null);
  const [pending, startTransition] = useTransition();
  const next = status === "paused" ? "active" : "paused";
  return (
    <div className="space-y-2">
      <Button
        size="sm"
        variant="outline"
        disabled={pending}
        onClick={() => startTransition(async () => setMessage(await setStatus(toolId, next)))}
      >
        {pending ? "Saving…" : status === "paused" ? "Resume" : "Pause"}
      </Button>
      {message ? (
        <Notice tone={message.ok ? "success" : "danger"}>{message.ok ? message.message : message.error}</Notice>
      ) : null}
    </div>
  );
}

const KINDS: { value: ScheduleDraft["kind"]; label: string }[] = [
  { value: "default", label: "The tool's own schedule" },
  { value: "custom", label: "My schedule" },
  { value: "off", label: "No scheduled runs" },
];

export function ScheduleEditor({
  toolId,
  name,
  schedule,
  defaultCron,
  setSchedule,
}: {
  toolId: string;
  name: string;
  schedule: ToolSchedule;
  /** The release's own cron (null: it has none). */
  defaultCron: string | null;
  setSchedule: (toolId: string, schedule: ToolScheduleChange) => Promise<ActionResult>;
}) {
  const [open, setOpen] = useState(false);
  const [draft, setDraft] = useState<ScheduleDraft>(() => draftOf(schedule));
  const [error, setError] = useState<string | null>(null);
  const [message, setMessage] = useState<ActionResult | null>(null);
  const [pending, startTransition] = useTransition();
  const id = (part: string) => `${toolId}-schedule-${part}`;
  const set = (change: Partial<ScheduleDraft>) => {
    setError(null);
    setDraft((old) => ({ ...old, ...change }));
  };
  const asked = scheduleChange(draft);

  function submit(e: FormEvent) {
    e.preventDefault();
    if ("error" in asked) {
      setError(asked.error);
      return;
    }
    setMessage(null);
    startTransition(async () => {
      const result = await setSchedule(toolId, asked.change);
      setMessage(result);
      if (result.ok) setOpen(false);
    });
  }

  const notice = message ? (
    <Notice tone={message.ok ? "success" : "danger"}>{message.ok ? message.message : message.error}</Notice>
  ) : null;
  if (!open) {
    return (
      <div className="space-y-2">
        <Button
          size="sm"
          variant="outline"
          onClick={() => {
            setDraft(draftOf(schedule));
            setError(null);
            setMessage(null);
            setOpen(true);
          }}
        >
          Schedule…
        </Button>
        {notice}
      </div>
    );
  }
  const timed = draft.repeat !== "hourly" && draft.repeat !== "cron";
  return (
    <form onSubmit={submit} className="w-full space-y-3 rounded-md border border-border p-3" aria-label={`Schedule ${name}`} noValidate>
      <fieldset className="space-y-2">
        <legend className="text-sm font-medium">Scheduled runs</legend>
        {KINDS.map((k) => (
          <label key={k.value} className="flex items-start gap-2 text-sm">
            <input
              type="radio"
              name={id("kind")}
              value={k.value}
              checked={draft.kind === k.value}
              onChange={() => set({ kind: k.value })}
              className="mt-1"
            />
            <span>
              {k.label}
              {k.value === "default" ? (
                <span className="block text-xs text-muted-foreground">
                  {defaultCron ? cronText(defaultCron) : "None: it runs when someone starts it"}
                </span>
              ) : null}
            </span>
          </label>
        ))}
      </fieldset>
      {draft.kind === "custom" ? (
        <div className="space-y-2">
          <div className="space-y-1">
            <Label htmlFor={id("repeat")}>Repeats</Label>
            <Select id={id("repeat")} value={draft.repeat} onChange={(e) => set({ repeat: e.target.value as Repeat })}>
              {REPEATS.map((r) => (
                <option key={r.value} value={r.value}>
                  {r.label}
                </option>
              ))}
            </Select>
          </div>
          {draft.repeat === "weekly" ? (
            <div className="space-y-1">
              <Label htmlFor={id("weekday")}>On</Label>
              <Select id={id("weekday")} value={draft.weekday} onChange={(e) => set({ weekday: e.target.value })}>
                {WEEKDAYS.map((d, i) => (
                  <option key={d} value={String(i)}>
                    {d}
                  </option>
                ))}
              </Select>
            </div>
          ) : null}
          {draft.repeat === "monthly" ? (
            <div className="space-y-1">
              <Label htmlFor={id("day")}>On day</Label>
              <Select id={id("day")} value={draft.day} onChange={(e) => set({ day: e.target.value })}>
                {Array.from({ length: 31 }, (_, i) => String(i + 1)).map((d) => (
                  <option key={d} value={d}>
                    {d}
                  </option>
                ))}
              </Select>
              <p className="text-xs text-muted-foreground">A month without that day has no run.</p>
            </div>
          ) : null}
          {timed ? (
            <div className="space-y-1">
              <Label htmlFor={id("time")}>At</Label>
              <Input id={id("time")} type="time" value={draft.time} onChange={(e) => set({ time: e.target.value })} />
            </div>
          ) : null}
          {draft.repeat === "hourly" ? (
            <div className="space-y-1">
              <Label htmlFor={id("minute")}>Minutes past the hour</Label>
              <Input
                id={id("minute")}
                type="number"
                inputMode="numeric"
                min={0}
                max={59}
                step={1}
                value={draft.minute}
                onChange={(e) => set({ minute: e.target.value })}
              />
            </div>
          ) : null}
          {draft.repeat === "cron" ? (
            <div className="space-y-1">
              <Label htmlFor={id("cron")}>Cron (minute, hour, day of the month, month, day of the week)</Label>
              <Input
                id={id("cron")}
                className="font-mono"
                maxLength={64}
                placeholder="30 7 * * 1-5"
                value={draft.cron}
                onChange={(e) => set({ cron: e.target.value })}
              />
            </div>
          ) : null}
          <p className="text-xs text-muted-foreground" aria-live="polite">
            {"change" in asked && asked.change.cron
              ? `${cronText(asked.change.cron)}, in ${schedule.timezone}. At most once an hour.`
              : `In ${schedule.timezone}. At most once an hour.`}
          </p>
        </div>
      ) : null}
      {error ? (
        <p role="alert" className="text-xs text-destructive">
          {error}
        </p>
      ) : null}
      <div className="flex gap-2">
        <Button type="submit" size="sm" disabled={pending}>
          {pending ? "Saving…" : "Save"}
        </Button>
        <Button type="button" size="sm" variant="ghost" onClick={() => setOpen(false)}>
          Cancel
        </Button>
      </div>
      {notice}
    </form>
  );
}
