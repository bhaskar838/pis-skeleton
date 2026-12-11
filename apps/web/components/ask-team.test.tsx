import type { ConciergeCase, ConciergeHelp } from "@dcs/api-client";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import type { AskResult } from "@/app/(app)/studio/mapping/actions";

import { AskTeam, type AskTeamProps } from "./mapping/ask-team";

const DATASET = "8c1f9a52-41b5-4bb4-9a8b-2f0e1c3d4e5f";

const CASE: ConciergeCase = {
  id: "0193b4c2-7a1e-7c3d-8e9f-0a1b2c3d4e5f",
  kind: "mapping_help",
  status: "open",
  reason: "fields",
  created_at: new Date(Date.now() - 3_600_000).toISOString(),
  updated_at: null,
  resolved_at: null,
};

function panel(extra: Partial<AskTeamProps> = {}) {
  const askTeam = vi.fn<(datasetId: string, reason: string) => Promise<AskResult>>(async () => ({
    ok: true,
    asked: { ...CASE, reason: "dry_run", created: true } satisfies ConciergeHelp,
  }));
  const props: AskTeamProps = { datasetId: DATASET, latest: null, canAsk: true, askTeam, ...extra };
  render(<AskTeam {...props} />);
  return props;
}

describe("AskTeam", () => {
  it("sends a reason from the list and shows the request", async () => {
    const props = panel();
    fireEvent.click(screen.getByRole("button", { name: "Ask the DCS team" }));
    fireEvent.change(screen.getByLabelText("What is wrong?"), { target: { value: "dry_run" } });
    fireEvent.click(screen.getByRole("button", { name: "Send to the DCS team" }));
    await waitFor(() => expect(screen.getByText("Waiting for the DCS team")).toBeInTheDocument());
    expect(props.askTeam).toHaveBeenCalledWith(DATASET, "dry_run");
    expect(screen.getByText(/The dry run fails and I can't see why/)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Ask the DCS team/ })).toBeNull(); // one open request per dataset
  });

  it("shows the API's refusal and keeps the form", async () => {
    panel({
      askTeam: vi.fn(async () => ({ ok: false as const, error: "The request could not be sent just now." })),
    });
    fireEvent.click(screen.getByRole("button", { name: "Ask the DCS team" }));
    fireEvent.click(screen.getByRole("button", { name: "Send to the DCS team" }));
    await waitFor(() => expect(screen.getByRole("alert")).toHaveTextContent("could not be sent"));
    // the refusal shows as soon as the request returns; the button reads "Sending…" until the transition ends
    expect(await screen.findByRole("button", { name: "Send to the DCS team" })).toBeEnabled();
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(screen.getByRole("button", { name: "Ask the DCS team" })).toBeInTheDocument();
  });

  it("shows an open request without a button, and offers a new one once it is resolved", () => {
    panel({ latest: { ...CASE, status: "in_progress" } });
    expect(screen.getByText("The DCS team is on it")).toBeInTheDocument();
    expect(screen.queryByRole("button")).toBeNull();
  });

  it("lets a person ask again after a resolved request", () => {
    panel({ latest: { ...CASE, status: "resolved", resolved_at: CASE.created_at } });
    expect(screen.getByText("Resolved")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Ask the DCS team again" })).toBeInTheDocument();
  });

  it("tells a reader who may ask", () => {
    panel({ canAsk: false });
    expect(screen.queryByRole("button")).toBeNull();
    expect(screen.getByText(/Someone who can edit mappings/)).toBeInTheDocument();
  });
});
