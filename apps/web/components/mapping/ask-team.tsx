"use client";

/**
 * Ask the DCS team (D-03, ADR-0078): a person who cannot get a dataset's mapping right asks DCS staff, who see the
 * request in their concierge queue (M-08). The request names the dataset and a reason from a fixed list; staff see
 * counts and CBM names, never the data. One request stays open per dataset, and its status shows here.
 */
import type { ConciergeCase } from "@dcs/api-client";
import { Badge, Button, Card, CardContent, CardDescription, CardHeader, CardTitle, Field, Notice, relativeTime, Select } from "@dcs/ui";
import { useState, useTransition } from "react";

import type { AskResult } from "@/app/(app)/studio/mapping/actions";
import { HELP_REASONS, type HelpReason, isOpen, reasonText, statusText } from "@/lib/concierge";

export interface AskTeamProps {
  datasetId: string;
  latest: ConciergeCase | null;
  canAsk: boolean;
  askTeam: (datasetId: string, reason: string) => Promise<AskResult>;
}

export function AskTeam({ datasetId, latest, canAsk, askTeam }: AskTeamProps) {
  const [current, setCurrent] = useState<ConciergeCase | null>(latest);
  const [asking, setAsking] = useState(false);
  const [reason, setReason] = useState<HelpReason>("fields");
  const [error, setError] = useState<string | null>(null);
  const [pending, startTransition] = useTransition();
  const open = current !== null && isOpen(current);

  function send() {
    setError(null);
    startTransition(async () => {
      const result = await askTeam(datasetId, reason);
      if (!result.ok) {
        setError(result.error);
        return;
      }
      setCurrent(result.asked);
      setAsking(false);
    });
  }

  return (
    <Card>
      <CardHeader>
        <CardTitle>DCS team</CardTitle>
        <CardDescription>Stuck? Ask the DCS team. They see the dataset&apos;s counts and the mapping&apos;s fields, never your data.</CardDescription>
      </CardHeader>
      <CardContent className="space-y-3 text-sm">
        {current ? (
          <p>
            <Badge tone={open ? "warning" : "success"}>{statusText(current.status)}</Badge>{" "}
            <span className="text-muted-foreground">
              Asked {relativeTime(current.created_at)}: {reasonText(current.reason)}
            </span>
          </p>
        ) : null}
        {error ? <Notice tone="danger">{error}</Notice> : null}
        {canAsk && !open ? (
          asking ? (
            <div className="space-y-2">
              <Field label="What is wrong?" htmlFor="help-reason">
                <Select id="help-reason" value={reason} onChange={(e) => setReason(e.target.value as HelpReason)}>
                  {Object.entries(HELP_REASONS).map(([value, label]) => (
                    <option key={value} value={value}>
                      {label}
                    </option>
                  ))}
                </Select>
              </Field>
              <div className="flex gap-2">
                <Button size="sm" onClick={send} disabled={pending}>
                  {pending ? "Sending…" : "Send to the DCS team"}
                </Button>
                <Button size="sm" variant="ghost" onClick={() => setAsking(false)} disabled={pending}>
                  Cancel
                </Button>
              </div>
            </div>
          ) : (
            <Button size="sm" variant="outline" onClick={() => setAsking(true)}>
              {current ? "Ask the DCS team again" : "Ask the DCS team"}
            </Button>
          )
        ) : null}
        {!canAsk && !current ? <p className="text-muted-foreground">Someone who can edit mappings can ask the DCS team.</p> : null}
      </CardContent>
    </Card>
  );
}
