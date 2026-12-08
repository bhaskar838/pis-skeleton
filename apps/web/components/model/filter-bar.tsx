"use client";

/**
 * D-07 filter bar: pick a column, an operator the API accepts for it (GET /v1/core lists them) and a value, then
 * open the page with that filter added. The filters themselves live in the address, so a filtered page can be shared.
 */
import type { CoreColumn } from "@dcs/api-client";
import { Button, Input, Label, Select } from "@dcs/ui";
import { useRouter } from "next/navigation";
import { type FormEvent, useState } from "react";

import { columnLabel, composeFilter, MAX_FILTERS, modelHref, opLabel, takesValue, valueInput } from "@/lib/model";

export interface FilterBarProps {
  entity: string;
  columns: CoreColumn[];
  filters: string[];
  deleted: boolean;
}

export function FilterBar({ entity, columns, filters, deleted }: FilterBarProps) {
  const router = useRouter();
  const filterable = columns.filter((c) => c.filters.length > 0);
  const [field, setField] = useState(filterable[0]?.name ?? "");
  const column = filterable.find((c) => c.name === field);
  const ops = column?.filters ?? [];
  const [op, setOp] = useState(ops[0] ?? "eq");
  const [value, setValue] = useState("");
  if (!column) return null;
  const full = filters.length >= MAX_FILTERS;
  const input = valueInput(column.type);
  const choices = column.type === "bool" ? ["true", "false"] : column.values;

  function chooseField(name: string) {
    const next = filterable.find((c) => c.name === name);
    setField(name);
    setOp(next?.filters[0] ?? "eq");
    setValue("");
  }

  function submit(e: FormEvent) {
    e.preventDefault();
    if (takesValue(op) && !value.trim()) return;
    router.push(modelHref(entity, [...filters, composeFilter(field, op, value.trim())], { deleted }));
  }

  return (
    <form onSubmit={submit} className="flex flex-wrap items-end gap-2" aria-label="Add a filter">
      <div className="flex flex-col gap-1">
        <Label htmlFor="filter-field">Field</Label>
        <Select id="filter-field" value={field} onChange={(e) => chooseField(e.target.value)}>
          {filterable.map((c) => (
            <option key={c.name} value={c.name}>
              {columnLabel(c)}
            </option>
          ))}
        </Select>
      </div>
      <div className="flex flex-col gap-1">
        <Label htmlFor="filter-op">Condition</Label>
        <Select id="filter-op" value={op} onChange={(e) => setOp(e.target.value)}>
          {ops.map((o) => (
            <option key={o} value={o}>
              {opLabel(o, column.type)}
            </option>
          ))}
        </Select>
      </div>
      {takesValue(op) ? (
        <div className="flex flex-col gap-1">
          <Label htmlFor="filter-value">Value{input.hint ? ` (${input.hint})` : ""}</Label>
          {input.kind === "select" ? (
            <Select id="filter-value" value={value} onChange={(e) => setValue(e.target.value)}>
              <option value="">Choose…</option>
              {choices.map((v) => (
                <option key={v} value={v}>
                  {column.type === "bool" ? (v === "true" ? "Yes" : "No") : v.replace(/_/g, " ")}
                </option>
              ))}
            </Select>
          ) : (
            <Input
              id="filter-value"
              type={input.inputType}
              step={input.inputType === "number" ? "any" : undefined}
              maxLength={200}
              value={value}
              onChange={(e) => setValue(e.target.value)}
            />
          )}
        </div>
      ) : null}
      <Button type="submit" size="sm" disabled={full || (takesValue(op) && !value.trim())}>
        Add filter
      </Button>
    </form>
  );
}
