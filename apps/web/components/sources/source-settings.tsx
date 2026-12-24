"use client";

/**
 * S-08 settings (ADR-0039): the source's name, and pausing it. A paused source takes no new files on its channel;
 * files already received finish. For the e-mail source this is the same switch as the address's in the upload centre.
 */
import type { Source } from "@dcs/api-client";
import { Button, Card, CardContent, CardDescription, CardHeader, CardTitle, Field, Input, Notice } from "@dcs/ui";
import { useState, useTransition } from "react";

import type { SourceResult } from "@/app/(app)/sources/actions";
import { isSynced } from "@/lib/sources";

export interface SourceSettingsProps {
  source: Source;
  canWrite: boolean;
  update: (sourceId: string, patch: { name?: string; status?: "active" | "paused" }) => Promise<SourceResult>;
}

/** What pausing stops, per channel. */
export function pauseEffect(channel: string): string {
  if (channel === "email") return "Messages sent to the e-mail-in address are refused and bounced to the sender.";
  if (channel === "sftp") return "SFTP clients can still log in, but new files are refused.";
  if (channel === "upload") return "Nobody can upload files in the upload centre.";
  if (isSynced(channel)) return "DCS stops syncing it, and nobody can sync it now.";
  return "No new data is taken from this source.";
}

export function SourceSettings({ source, canWrite, update }: SourceSettingsProps) {
  const [current, setCurrent] = useState(source);
  const [name, setName] = useState(source.name);
  const [error, setError] = useState<string>();
  const [saved, setSaved] = useState<string>();
  const [pending, startTransition] = useTransition();
  const paused = current.status === "paused";

  function run(patch: { name?: string; status?: "active" | "paused" }, done: string) {
    setError(undefined);
    setSaved(undefined);
    startTransition(async () => {
      const result = await update(current.id, patch);
      if (!result.ok) {
        setError(result.error);
        return;
      }
      setCurrent(result.source);
      setName(result.source.name);
      setSaved(done);
    });
  }

  return (
    <div className="flex flex-col gap-4">
      {!canWrite ? <Notice>You can see this source&apos;s settings. Owners, admins and data managers can change them.</Notice> : null}
      {error ? <Notice tone="danger">{error}</Notice> : null}
      {saved ? <Notice tone="success">{saved}</Notice> : null}
      <Card>
        <CardHeader>
          <CardTitle>Name</CardTitle>
          <CardDescription>How this source is shown across DCS. Names are unique in your organisation.</CardDescription>
        </CardHeader>
        <CardContent>
          <form
            className="flex flex-wrap items-end gap-3"
            onSubmit={(e) => {
              e.preventDefault();
              run({ name }, "Name saved.");
            }}
          >
            <Field label="Source name" htmlFor="source-name">
              <Input
                id="source-name"
                value={name}
                maxLength={120}
                required
                disabled={!canWrite || pending}
                onChange={(e) => setName(e.target.value)}
              />
            </Field>
            {canWrite ? (
              <Button type="submit" disabled={pending || name.trim() === "" || name.trim() === current.name}>
                Save name
              </Button>
            ) : null}
          </form>
        </CardContent>
      </Card>
      <Card>
        <CardHeader>
          <CardTitle>{paused ? "Paused" : "Pause this source"}</CardTitle>
          <CardDescription>
            {paused
              ? isSynced(current.channel)
                ? "This source is not synced. Resume it to sync again."
                : "This source takes no new files. Resume it to accept files again."
              : `${pauseEffect(current.channel)} ${isSynced(current.channel) ? "A sync already under way finishes." : "Files already received are still processed."}`}
          </CardDescription>
        </CardHeader>
        {canWrite ? (
          <CardContent>
            <Button
              variant={paused ? "default" : "outline"}
              disabled={pending}
              onClick={() => run({ status: paused ? "active" : "paused" }, paused ? "Source resumed." : "Source paused.")}
            >
              {paused ? "Resume" : "Pause"}
            </Button>
          </CardContent>
        ) : null}
      </Card>
      <p className="text-xs text-muted-foreground">
        Deleting a source and the data it brought in is not available yet: it arrives with data retention controls.
      </p>
    </div>
  );
}
