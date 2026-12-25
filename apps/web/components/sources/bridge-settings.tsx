"use client";

/**
 * S-08's settings for a source on a paired computer (P5-T8b, ADR-0164): which computer's Tally the company is read in,
 * and from which day, or which folder (P5-T5d, ADR-0168), database (P5-T5b, ADR-0178) or ODBC data source (P5-T5c,
 * ADR-0180) is read. A company itself never changes: another company is another source. The API decides, and its words are shown: nothing moves while a sync runs.
 */
import type { BridgeSettingsIn, BridgeSource } from "@dcs/api-client";
import { Button, Card, CardContent, CardDescription, CardHeader, CardTitle, Field, Input, Notice, Select } from "@dcs/ui";
import { type FormEvent, useState, useTransition } from "react";

import type { SourceResult } from "@/app/(app)/sources/actions";
import { dayProblem, FIRST_DAY, isDatabase, isFolder, localDay, type Place, placeKey } from "@/lib/bridge";

/** What the form says of each kind of place. A Tally's company is named beside its words. */
const WORDS = {
  tally: {
    label: "Computer",
    choose: "Choose a computer",
    hint: "A Tally its owner allows DCS to read. The company has to be open in it.",
    about: "Another company is another source: add it on the DCS Bridge page.",
  },
  folder: {
    label: "Folder",
    choose: "Choose a folder",
    hint: "A folder its owner allows DCS to read. Which files count is set on the DCS Bridge page there.",
    about:
      "Choose another folder when this one moved, or when its computer was replaced. DCS then looks at every file there, and records none twice.",
  },
  database: {
    label: "Database",
    choose: "Choose a database",
    hint: "A database of the same kind that its owner allows DCS to read.",
    about:
      "Choose another place when the database moved, or when its computer was replaced. DCS then reads the chosen tables whole once. A different database is another source: add it on the DCS Bridge page.",
  },
  odbc: {
    label: "Access file or data source",
    choose: "Choose one",
    hint: "An Access file or an ODBC data source that its owner allows DCS to read.",
    about:
      "Choose another place when the file or the data source moved, or when its computer was replaced. DCS then reads the chosen tables whole once. Different data is another source: add it on the DCS Bridge page.",
  },
};

function kindOf(adapter: string): keyof typeof WORDS {
  if (adapter === "odbc") return "odbc";
  return isFolder(adapter) ? "folder" : isDatabase(adapter) ? "database" : "tally";
}

export function BridgeSettings({
  sourceId,
  bridge,
  places,
  canWrite,
  save,
}: {
  sourceId: string;
  bridge: BridgeSource;
  places: Place[];
  canWrite: boolean;
  save: (sourceId: string, settings: BridgeSettingsIn) => Promise<SourceResult>;
}) {
  const [saved, setSaved] = useState({ place: placeKey(bridge), from: bridge.from_day ?? "" });
  const [place, setPlace] = useState(saved.place);
  const [from, setFrom] = useState(saved.from);
  const [error, setError] = useState<string>();
  const [done, setDone] = useState(false);
  const [pending, startTransition] = useTransition();
  const chosen = places.find((p) => placeKey(p) === place);
  const changed = place !== saved.place || from !== saved.from;
  const disabled = !canWrite || pending;
  const kind = kindOf(bridge.adapter);
  const words = WORDS[kind];

  function submit(e: FormEvent) {
    e.preventDefault();
    setDone(false);
    const day = dayProblem(from, localDay());
    setError(day);
    if (day || !chosen) return;
    startTransition(async () => {
      const result = await save(sourceId, { agent_id: chosen.agent_id, resource_id: chosen.resource_id, from_day: from || null });
      if (!result.ok) return setError(result.error);
      setSaved({ place, from });
      setDone(true);
    });
  }

  return (
    <Card>
      <CardHeader>
        <CardTitle>Where it is read</CardTitle>
        <CardDescription>
          {bridge.company ? `${bridge.company.name}, in Tally. ` : ""}
          {words.about}
        </CardDescription>
      </CardHeader>
      <CardContent>
        <form onSubmit={submit} className="flex flex-col gap-4" aria-label="Where it is read" noValidate>
          <Field label={words.label} htmlFor="bridge-place" hint={words.hint}>
            <Select id="bridge-place" value={chosen ? place : ""} disabled={disabled} onChange={(e) => setPlace(e.target.value)}>
              {chosen ? null : <option value="">{words.choose}</option>}
              {places.map((p) => (
                <option key={placeKey(p)} value={placeKey(p)}>
                  {p.label}
                </option>
              ))}
            </Select>
          </Field>
          {kind !== "tally" ? null : (
            <Field
              label="Vouchers from"
              htmlFor="bridge-from"
              hint="Empty: this financial year and the two before it. An earlier day brings the older vouchers with the next sync; a later one deletes nothing."
            >
              <Input
                id="bridge-from"
                type="date"
                className="w-48"
                min={FIRST_DAY}
                value={from}
                disabled={disabled}
                onChange={(e) => setFrom(e.target.value)}
              />
            </Field>
          )}
          {error ? <Notice tone="danger">{error}</Notice> : null}
          {done ? <Notice tone="success">Saved. The next sync follows it.</Notice> : null}
          {canWrite ? (
            <Button type="submit" className="w-fit" disabled={pending || !changed || !chosen}>
              {pending ? "Saving…" : "Save"}
            </Button>
          ) : null}
        </form>
      </CardContent>
    </Card>
  );
}
