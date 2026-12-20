"use client";

/**
 * The parts S-03 and S-08 share for an API source (P4-T9a): a key auth's fields, the connector's settings drawn from
 * its `config_schema` (plain fields, else JSON), and the stream picker. Titles, help and descriptions come from the
 * connector's spec: text only. A secret field is a password input the browser neither fills nor remembers.
 */
import type { ConnectorAuthField, ConnectorStream } from "@dcs/api-client";
import { Input, Label } from "@dcs/ui";

import { FieldInput } from "@/components/toolkit/my-tools-actions";
import { readMode } from "@/lib/connectors";
import type { ParamField, Values } from "@/lib/mytools";

export function CredentialFields({
  idPrefix,
  fields,
  values,
  errors,
  disabled,
  onChange,
}: {
  idPrefix: string;
  fields: ConnectorAuthField[];
  values: Record<string, string>;
  errors: Record<string, string>;
  disabled?: boolean;
  onChange: (name: string, value: string) => void;
}) {
  return (
    <div className="flex flex-col gap-3">
      {fields.map((f) => {
        const id = `${idPrefix}-${f.name}`;
        const error = errors[f.name];
        return (
          <div key={f.name} className="flex flex-col gap-1.5">
            <Label htmlFor={id}>{f.title}</Label>
            <Input
              id={id}
              name={f.name}
              type={f.secret ? "password" : "text"}
              autoComplete={f.secret ? "new-password" : "off"}
              spellCheck={false}
              autoCapitalize="none"
              maxLength={f.max_length ?? undefined}
              value={values[f.name] ?? ""}
              disabled={disabled}
              aria-invalid={error ? true : undefined}
              aria-describedby={error ? `${id}-error` : undefined}
              onChange={(e) => onChange(f.name, e.target.value)}
            />
            {error ? (
              <p id={`${id}-error`} className="text-xs text-destructive">
                {error}
              </p>
            ) : null}
          </div>
        );
      })}
    </div>
  );
}

export function SettingsFields({
  idPrefix,
  fields,
  simple,
  values,
  json,
  errors,
  disabled,
  onChange,
  onJson,
}: {
  idPrefix: string;
  fields: ParamField[];
  simple: boolean;
  values: Values;
  json: string;
  errors: Record<string, string>;
  disabled?: boolean;
  onChange: (name: string, value: string | boolean) => void;
  onJson: (text: string) => void;
}) {
  if (!simple) {
    return (
      <div className="flex flex-col gap-1.5">
        <Label htmlFor={`${idPrefix}-json`}>Settings (JSON)</Label>
        <textarea
          id={`${idPrefix}-json`}
          className="min-h-32 w-full rounded-md border border-border bg-background p-2 font-mono text-xs"
          value={json}
          disabled={disabled}
          onChange={(e) => onJson(e.target.value)}
          aria-invalid={errors.json ? true : undefined}
          aria-describedby={errors.json ? `${idPrefix}-json-error` : undefined}
        />
        {errors.json ? (
          <p id={`${idPrefix}-json-error`} className="text-xs text-destructive">
            {errors.json}
          </p>
        ) : null}
      </div>
    );
  }
  return (
    <fieldset disabled={disabled} className="flex flex-col gap-3">
      {fields.map((f) => (
        <FieldInput
          key={f.name}
          id={`${idPrefix}-${f.name}`}
          field={f}
          value={values[f.name]}
          error={errors[f.name]}
          onChange={(v) => onChange(f.name, v)}
        />
      ))}
    </fieldset>
  );
}

export function StreamPicker({
  streams,
  chosen,
  error,
  disabled,
  onChange,
}: {
  streams: Pick<ConnectorStream, "name" | "title" | "description" | "cursor_field">[];
  chosen: string[];
  error?: string;
  disabled?: boolean;
  onChange: (chosen: string[]) => void;
}) {
  const set = new Set(chosen);
  return (
    <fieldset disabled={disabled} aria-describedby={error ? "streams-error" : undefined}>
      <legend className="sr-only">Data to read</legend>
      <ul className="flex flex-col divide-y divide-border rounded-md border border-border">
        {streams.map((s) => {
          const id = `stream-${s.name}`;
          return (
            <li key={s.name} className="flex items-start gap-3 p-3">
              <input
                id={id}
                type="checkbox"
                className="mt-1"
                checked={set.has(s.name)}
                onChange={(e) => onChange(e.target.checked ? [...chosen, s.name] : chosen.filter((n) => n !== s.name))}
              />
              <div className="text-sm">
                <Label htmlFor={id}>{s.title}</Label>
                {s.description ? <p className="text-muted-foreground">{s.description}</p> : null}
                <p className="text-xs text-muted-foreground">{readMode(s)}</p>
              </div>
            </li>
          );
        })}
      </ul>
      {error ? (
        <p id="streams-error" className="mt-1 text-xs text-destructive">
          {error}
        </p>
      ) : null}
    </fieldset>
  );
}
