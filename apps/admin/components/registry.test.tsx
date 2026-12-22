import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import type { Candidate, RegistryEntry } from "@/lib/registry";

import { CandidateTable, Evidence, HealthView, RegistryTable, Versions } from "./registry";
import { OperatorForm } from "./registry-forms";

const done = (name: string) =>
  vi.fn(async (_: unknown, form: FormData) => ({ ok: true, message: `${name} ${[...form.entries()].map(([k, v]) => `${k}=${String(v)}`).join(" ")}` }));
const changeConnector = done("changed");
const triageCandidate = done("triaged");
vi.mock("@/app/actions", () => ({
  changeConnector: (s: unknown, f: FormData) => changeConnector(s, f),
  triageCandidate: (s: unknown, f: FormData) => triageCandidate(s, f),
}));

const ENTRY: RegistryEntry = {
  id: "zoho_crm",
  display_name: "Zoho CRM",
  categories: ["crm"],
  deployment: "cloud",
  coverage: "FULL",
  connector: "zoho_crm",
  versions: [{ version: "1.0.0", status: "active", released_at: "2026-12-22T00:00:00Z" }],
  spec_rate_per_second: 2,
  verified_source: "https://www.zoho.com/crm/developer/docs/api/v8/get-records.html",
  verified_at: "2026-12-21",
  in_release: true,
  enabled: true,
  operator_aliases: ["zoho"],
  operator_notes: "Watch the EU accounts",
  rate_per_second: 1.5,
  operator_updated_at: "2026-12-22T01:00:00Z",
  health: { runs: 20, succeeded: 16, partial: 1, failed: 3, error_rate: 0.2, reasons: { unauthorized: 3, rate_limited: 1 }, last_run_at: "2026-12-22T00:30:00Z" },
};

const LEDGER: RegistryEntry = {
  ...ENTRY,
  id: "busy",
  display_name: "Busy <Accounting>",
  connector: null,
  versions: [],
  spec_rate_per_second: null,
  verified_source: null,
  verified_at: null,
  enabled: false,
  in_release: false,
  operator_aliases: [],
  operator_notes: null,
  rate_per_second: null,
  health: null,
};

describe("M-04 registry", () => {
  it("lists entries with coverage, connector, week and state", () => {
    render(<RegistryTable entries={[ENTRY, LEDGER]} />);
    const rows = screen.getAllByRole("row");
    expect(within(rows[1] as HTMLElement).getByRole("link", { name: "Zoho CRM" })).toHaveAttribute("href", "/connectors/zoho_crm");
    expect(within(rows[1] as HTMLElement).getByText("zoho_crm 1.0.0")).toBeInTheDocument();
    expect(within(rows[1] as HTMLElement).getByText("20% of 20 syncs failed or partial")).toBeInTheDocument();
    expect(within(rows[1] as HTMLElement).getByText("1.5/s")).toBeInTheDocument();
    expect(within(rows[2] as HTMLElement).getByText("Busy <Accounting>")).toBeInTheDocument(); // text, never markup
    expect(within(rows[2] as HTMLElement).getByText("Hypothesis")).toBeInTheDocument();
    expect(within(rows[2] as HTMLElement).getByText("Disabled")).toBeInTheDocument();
    expect(within(rows[2] as HTMLElement).getByText("Not in this release")).toBeInTheDocument();
    expect(within(rows[2] as HTMLElement).getByText("No connector")).toBeInTheDocument();
  });

  it("says when nothing matches", () => {
    render(<RegistryTable entries={[]} />);
    expect(screen.getByText("No entries")).toBeInTheDocument();
  });

  it("shows the evidence, the versions and the week's reasons", () => {
    render(
      <>
        <Evidence entry={ENTRY} />
        <Versions entry={ENTRY} />
        <HealthView health={ENTRY.health ?? null} />
      </>,
    );
    expect(screen.getByRole("link", { name: ENTRY.verified_source ?? "" })).toHaveAttribute("rel", "noreferrer noopener");
    expect(screen.getByRole("table", { name: "Connector versions" })).toHaveTextContent("1.0.0active");
    expect(within(screen.getByRole("list", { name: "Reasons" })).getAllByRole("listitem").map((li) => li.textContent)).toEqual([
      "unauthorized3",
      "rate_limited1",
    ]);
  });

  it("says what an entry without a connector, or not shipped, has", () => {
    const { rerender } = render(<Versions entry={LEDGER} />);
    expect(screen.getByText("The seed names no connector.")).toBeInTheDocument();
    rerender(<Versions entry={{ ...LEDGER, connector: "busy" }} />);
    expect(screen.getByText("The seed names busy, which this deployment does not ship.")).toBeInTheDocument();
    rerender(<Evidence entry={LEDGER} />);
    expect(screen.getByText(/a hypothesis/)).toBeInTheDocument();
    rerender(<HealthView health={null} />);
    expect(screen.getByText(/nothing syncs from it/)).toBeInTheDocument();
  });

  it("sends the operator's values and keeps the rate field off without a connector", async () => {
    const { unmount } = render(<OperatorForm entry={ENTRY} />);
    expect(screen.getByLabelText("Aliases")).toHaveValue("zoho");
    fireEvent.change(screen.getByLabelText("Rate override (requests a second)"), { target: { value: "1" } });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(changeConnector).toHaveBeenCalled());
    const sent = changeConnector.mock.calls[0]?.[1] as FormData;
    expect(Object.fromEntries(sent)).toMatchObject({ catalog_id: "zoho_crm", enabled: "yes", rate: "1", spec_rate: "2" });
    unmount();
    render(<OperatorForm entry={LEDGER} />);
    expect(screen.getByLabelText("Rate override (requests a second)")).toBeDisabled();
    expect(screen.getByLabelText("Offered to organisations")).toHaveValue("no");
  });
});

const CANDIDATE: Candidate = {
  name_key: "gym brain",
  raw_name: "GymBrain",
  organisations: 3,
  status: "new",
  guess: "glofox",
  first_seen: "2026-12-20T00:00:00Z",
  last_seen: "2026-12-22T00:00:00Z",
};

describe("M-04 candidates", () => {
  it("lists names with their organisations and triages one for every organisation", async () => {
    render(<CandidateTable candidates={[CANDIDATE, { ...CANDIDATE, name_key: "old one", status: "merged", guess: null }]} canWrite />);
    const rows = screen.getAllByRole("row");
    expect(within(rows[1] as HTMLElement).getByText("GymBrain")).toBeInTheDocument();
    expect(within(rows[1] as HTMLElement).getByRole("link", { name: "glofox" })).toHaveAttribute("href", "/connectors/glofox");
    expect(within(rows[2] as HTMLElement).getByText("Done")).toBeInTheDocument();
    fireEvent.click(within(rows[1] as HTMLElement).getByRole("button", { name: "Mark for research" }));
    await waitFor(() => expect(triageCandidate).toHaveBeenCalled());
    expect(Object.fromEntries(triageCandidate.mock.calls[0]?.[1] as FormData)).toMatchObject({ name_key: "gym brain", action: "research" });
  });

  it("shows no triage to staff who may only read, and says when the list is empty", () => {
    const { rerender } = render(<CandidateTable candidates={[CANDIDATE]} canWrite={false} />);
    expect(screen.queryByRole("button")).toBeNull();
    rerender(<CandidateTable candidates={[]} canWrite />);
    expect(screen.getByText("No names here")).toBeInTheDocument();
  });
});
