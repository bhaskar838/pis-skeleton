import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import { type Fleet, filterFrom, type FleetAgent, type Release } from "@/lib/bridge";

import { FleetStates, FleetTable, FleetVersions, Releases } from "./bridge";
import { ImportReleaseForm } from "./bridge-forms";

const done = (name: string) =>
  vi.fn(async (_: unknown, form: FormData) => ({
    ok: true,
    message: `${name} ${[...form.entries()].map(([k, v]) => `${k}=${v instanceof File ? v.name : v}`).join(" ")}`,
  }));
const changeRollout = done("rollout");
const importRelease = done("import");
const revokeComputer = done("revoke");
vi.mock("@/app/actions", () => ({
  changeRollout: (s: unknown, f: FormData) => changeRollout(s, f),
  importRelease: (s: unknown, f: FormData) => importRelease(s, f),
  revokeComputer: (s: unknown, f: FormData) => revokeComputer(s, f),
}));

const AGENT: FleetAgent = {
  id: "0197f1a2-0000-7000-8000-000000000001",
  org_id: "0197f1a2-0000-7000-8000-00000000000a",
  tenant_id: "t_arjun",
  org_name: "Arjun <b>Traders</b>",
  os: "windows",
  os_version: "Windows 11 Pro (10.0.26100)",
  architecture: "amd64",
  version: "1.0.0",
  state: "overdue",
  last_seen_at: "2026-12-20T00:00:00Z",
  paired_at: "2026-12-01T00:00:00Z",
  adapters: { tally: 1, files: 2 },
  running_jobs: 1,
  spool_bytes: 2048,
  update: { version: "1.1.0", phase: "rolled_back", at: "2026-12-19T00:00:00Z" },
};
const QUIET: FleetAgent = { ...AGENT, id: "0197f1a2-0000-7000-8000-000000000002", state: "online", os: "linux", os_version: "", adapters: {}, running_jobs: 0, spool_bytes: 0, update: null };
const FLEET: Fleet = {
  items: [AGENT, QUIET],
  next_cursor: null,
  states: { online: 1, paused: 0, offline: 0, overdue: 1 },
  versions: [{ version: "1.0.0", agents: 2 }],
};
const RELEASE: Release = {
  version: "1.1.0",
  replaces_from: "1.0.0",
  released_at: "2026-12-18T00:00:00Z",
  key_id: "2027-01",
  status: "active",
  rollout_percent: 10,
  files: [{ os: "windows", architecture: "amd64", sha256: "00", size_bytes: 12 * 1024 * 1024 }],
  installers: [],
  imported_by: "ops@example.com",
  imported_at: "2026-12-18T01:00:00Z",
  changed_at: "2026-12-18T01:00:00Z",
  running: 1,
  standing: { rolled_back: 1, waiting: 3 },
};
const ALL = filterFrom({});

describe("M-06 computers", () => {
  it("counts the fleet by state, each a filter that a second click takes off", () => {
    const { rerender } = render(<FleetStates fleet={FLEET} filter={ALL} />);
    expect(screen.getByRole("link", { name: /Overdue\s*1/ })).toHaveAttribute("href", "/bridge?state=overdue");
    rerender(<FleetStates fleet={FLEET} filter={filterFrom({ state: "overdue" })} />);
    expect(screen.getByRole("link", { name: /Overdue/ })).toHaveAttribute("href", "/bridge");
    expect(screen.getByRole("link", { name: /Overdue/ })).toHaveAttribute("aria-current", "true");
  });

  it("lists each with its organisation, state, release and what it reads", () => {
    render(<FleetTable fleet={FLEET} filter={ALL} canWrite={false} />);
    const [, first, second] = screen.getAllByRole("row") as [HTMLElement, HTMLElement, HTMLElement];
    expect(within(first).getByRole("link", { name: "Arjun <b>Traders</b>" })).toHaveAttribute("href", `/tenants/${AGENT.org_id}`);
    for (const text of ["Overdue", "Went back", "Windows 11 Pro (10.0.26100)", "Tally, 2 × Folder", "1 running, 2.0 KB to send"]) {
      expect(within(first).getByText(text)).toBeInTheDocument();
    }
    for (const text of ["Online", "None offered", "Linux", "Nothing yet"]) expect(within(second).getByText(text)).toBeInTheDocument();
    expect(screen.queryByText("End pairing")).not.toBeInTheDocument(); // support only reads
  });

  it("ends a pairing for a reason, and comes back to the same list", async () => {
    render(<FleetTable fleet={{ ...FLEET, items: [AGENT] }} filter={filterFrom({ state: "overdue", q: "arjun" })} canWrite />);
    const form = screen.getByRole("form", { name: /End a pairing/, hidden: true });
    fireEvent.change(within(form).getByLabelText("Reason"), { target: { value: "lost" } });
    fireEvent.submit(form);
    await waitFor(() => expect(revokeComputer).toHaveBeenCalled());
    expect(await within(form).findByText(`revoke agent_id=${AGENT.id} back=q=arjun&state=overdue reason=lost`)).toBeInTheDocument();
  });

  it("says why a list is empty", () => {
    const none = { ...FLEET, items: [] };
    const { rerender } = render(<FleetTable fleet={none} filter={ALL} canWrite />);
    expect(screen.getByText("No paired computers yet")).toBeInTheDocument();
    rerender(<FleetTable fleet={none} filter={filterFrom({ q: "x" })} canWrite />);
    expect(screen.getByText("No computer matches")).toBeInTheDocument();
  });

  it("shows which versions run", () => {
    const { rerender } = render(<FleetVersions versions={FLEET.versions} />);
    expect(screen.getByRole("link", { name: "1.0.0" })).toHaveAttribute("href", "/bridge?version=1.0.0");
    rerender(<FleetVersions versions={[]} />);
    expect(screen.getByText("No paired computers.")).toBeInTheDocument();
  });
});

describe("M-06 releases", () => {
  it("shows how far each is rolled out and who has trouble with it", () => {
    render(<Releases releases={[RELEASE]} canWrite={false} />);
    expect(screen.getByText("Offered to 10%")).toBeInTheDocument();
    expect(screen.getByText("1 computer runs it")).toBeInTheDocument();
    expect(screen.getByText(/Windows amd64 12 MB/)).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Went back: 1" })).toHaveAttribute("href", "/bridge?offered=1.1.0&phase=rolled_back#computers");
    expect(screen.queryByRole("button")).not.toBeInTheDocument();
  });

  it("says which installers a release brings", () => {
    const { rerender } = render(<Releases releases={[RELEASE]} canWrite={false} />);
    expect(screen.getByText(/No installers: only computers that have the Bridge get it\./)).toBeInTheDocument();
    const msi = { name: "DCS-Bridge-1.1.0-x64.msi", kind: "msi" as const, os: "windows", architecture: "amd64", sha256: "01", size_bytes: 1 };
    rerender(<Releases releases={[{ ...RELEASE, installers: [msi] }]} canWrite={false} />);
    expect(screen.getByText(/Installers, on the Bridge page once offered to everyone: DCS-Bridge-1\.1\.0-x64\.msi\./)).toBeInTheDocument();
  });

  it("raises, pauses and withdraws one", async () => {
    render(<Releases releases={[RELEASE]} canWrite />);
    const form = screen.getByRole("form", { name: "Roll out 1.1.0" });
    fireEvent.change(within(form).getByLabelText("Offered to (%)"), { target: { value: "50" } });
    fireEvent.submit(form);
    expect(await within(form).findByText("rollout version=1.1.0 action=percent percent=50")).toBeInTheDocument();
    const pause = screen.getByRole("form", { name: "Pause 1.1.0" });
    fireEvent.submit(pause);
    expect(await within(pause).findByText("rollout version=1.1.0 action=pause")).toBeInTheDocument();
    const withdraw = screen.getByRole("form", { name: "Withdraw 1.1.0" });
    expect(within(withdraw).getByLabelText("Withdraw 1.1.0 for good")).toBeRequired();
  });

  it("offers nothing more for a withdrawn one, and says how to make the first", () => {
    const { rerender } = render(<Releases releases={[{ ...RELEASE, status: "withdrawn", running: 0, standing: {} }]} canWrite />);
    expect(screen.queryByRole("form")).not.toBeInTheDocument();
    expect(screen.getByText("0 computers run it")).toBeInTheDocument();
    rerender(<Releases releases={[]} canWrite />);
    expect(screen.getByText("No releases yet")).toBeInTheDocument();
  });

  it("takes a release's file", async () => {
    render(<ImportReleaseForm />);
    const file = new File(["{}"], "release.json", { type: "application/json" });
    fireEvent.change(screen.getByLabelText("release.json"), { target: { files: [file] } });
    fireEvent.submit(screen.getByRole("button", { name: "Take the release" }).closest("form") as HTMLFormElement);
    await waitFor(() => expect(importRelease).toHaveBeenCalled());
  });
});
