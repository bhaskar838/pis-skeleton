import type { BridgeAgent, BridgeInstaller, BridgeSource, Source, TallyCompanies } from "@dcs/api-client";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { SyncControls } from "./sources/api-source-controls";
import { PairComputer, PairedComputers, type PairedComputersProps } from "./sources/bridge-computers";
import { BridgeSettings } from "./sources/bridge-settings";

const push = vi.fn();
vi.mock("next/navigation", () => ({ useRouter: () => ({ push, refresh: vi.fn() }) }));
beforeEach(() => push.mockClear());

const SOURCE = { id: "s1", channel: "bridge" } as Source;

function agent(extra: Partial<BridgeAgent> = {}): BridgeAgent {
  return {
    id: "a1",
    hostname: "ACCOUNTS-PC",
    os: "windows",
    os_version: "Windows 11 Pro",
    architecture: "amd64",
    version: "0.1.0",
    online: true,
    overdue: false,
    paused: false,
    last_seen_at: "2026-12-24T09:00:00Z",
    paired_at: "2026-12-20T09:00:00Z",
    resources: [{ id: "r1", adapter: "tally", label: "Tally", state: "ready", engine: null }],
    ...extra,
  };
}

const OPEN: TallyCompanies = {
  companies: [
    { guid: "g1", name: "Acme Traders", books_from: "2023-04-01", source_id: null },
    { guid: "g2", name: "Acme Exports", books_from: null, source_id: "s9" },
  ],
  reason: null,
  looking: false,
};

function computers(extra: Partial<PairedComputersProps> = {}) {
  const props: PairedComputersProps = {
    agents: [agent()],
    canWrite: true,
    companies: vi.fn().mockResolvedValue({ ok: true, answer: OPEN }),
    connect: vi.fn().mockResolvedValue({ ok: true, source: SOURCE, runId: "r7" }),
    revoke: vi.fn().mockResolvedValue({ ok: true }),
    ...extra,
  };
  render(<PairedComputers {...props} />);
  return props;
}

describe("PairComputer (S-07)", () => {
  it("shows a new code once, and forgets it", async () => {
    const create = vi.fn().mockResolvedValue({ ok: true, code: { id: "c1", code: "ABCD2345", expires_at: "2026-12-24T09:15:00Z" } });
    render(<PairComputer create={create} />);
    expect(screen.queryByTestId("pairing-code")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Make a pairing code" }));
    expect((await screen.findByTestId("pairing-code")).textContent).toBe("ABCD-2345");
    fireEvent.click(screen.getByRole("button", { name: "Done" }));
    expect(screen.queryByTestId("pairing-code")).toBeNull();
    expect(create).toHaveBeenCalledTimes(1);
  });

  it("puts a code away once a new computer has used it", async () => {
    const code = { id: "c1", code: "ABCD2345", expires_at: "2026-12-24T09:15:00Z" };
    const create = vi.fn().mockResolvedValue({ ok: true, code });
    const { rerender } = render(<PairComputer create={create} computers={["a1", "a2"]} />);
    fireEvent.click(screen.getByRole("button", { name: "Make a pairing code" }));
    await screen.findByTestId("pairing-code");
    rerender(<PairComputer create={create} computers={["a2"]} />); // one was removed meanwhile
    expect(screen.getByTestId("pairing-code")).toBeInTheDocument();
    rerender(<PairComputer create={create} computers={["a3", "a2"]} />);
    expect(screen.queryByTestId("pairing-code")).toBeNull();
    expect(screen.getByRole("status").textContent).toBe("The computer is paired, and listed above. Another one needs a new code.");
    fireEvent.click(screen.getByRole("button", { name: "Make a pairing code" }));
    expect(await screen.findByTestId("pairing-code")).toBeInTheDocument();
    expect(screen.queryByText(/The computer is paired/)).toBeNull();
  });

  it("offers the installers of the newest release, Windows' first, each with its SHA-256", () => {
    const file = (kind: BridgeInstaller["kind"], architecture: BridgeInstaller["architecture"] = "amd64"): BridgeInstaller => ({
      name: `DCS-Bridge-1.1.0-${architecture}.${kind}`,
      kind,
      os: kind === "msi" ? "windows" : "linux",
      architecture,
      size_bytes: 14 * 1024 * 1024,
      sha256: `${kind}${architecture}`,
      url: `https://downloads.example.com/${kind}/${architecture}`,
    });
    const files = [file("deb", "arm64"), file("deb"), file("rpm"), file("msi")];
    const { rerender } = render(
      <PairComputer create={vi.fn()} installers={{ version: "1.1.0", released_at: "2026-12-24T10:00:00Z", files }} />,
    );
    expect(screen.getAllByRole("link").map((a) => [a.textContent, a.getAttribute("href")])).toEqual([
      ["Download for Windows14 MB", "https://downloads.example.com/msi/amd64"],
      ["Download for Debian or Ubuntu14 MB", "https://downloads.example.com/deb/amd64"],
      ["Download for Red Hat, Fedora or SUSE14 MB", "https://downloads.example.com/rpm/amd64"],
      ["Download for Debian or Ubuntu, ARM processor14 MB", "https://downloads.example.com/deb/arm64"],
    ]);
    expect(screen.getByText(/^Version 1\.1\.0/)).toBeInTheDocument();
    expect(screen.getByText("msiamd64")).toBeInTheDocument();
    rerender(<PairComputer create={vi.fn()} installers={{ version: null, released_at: null, files: [] }} />);
    expect(screen.queryByRole("link")).toBeNull();
    expect(screen.getByText(/Ask the DCS team for it/)).toBeInTheDocument();
  });

  it("says why there is no code", async () => {
    render(<PairComputer create={vi.fn().mockResolvedValue({ ok: false, error: "Try again in an hour." })} />);
    fireEvent.click(screen.getByRole("button", { name: "Make a pairing code" }));
    expect((await screen.findByRole("alert")).textContent).toBe("Try again in an hour.");
  });
});

describe("PairedComputers (S-07)", () => {
  it("says how each computer stands and what it lets DCS read", () => {
    computers({
      agents: [
        agent(),
        agent({ id: "a2", hostname: "BRANCH", online: false, resources: [] }),
        agent({ id: "a3", hostname: "STORE", resources: [{ id: "r3", adapter: "newer" as "odbc", label: "Billing", state: "ready", engine: null }] }),
      ],
    });
    const office = screen.getByRole("group", { name: "ACCOUNTS-PC" });
    expect(within(office).getByText("Online")).toBeTruthy();
    expect(within(office).getByText(/Windows 11 Pro · DCS Bridge 0.1.0/)).toBeTruthy();
    const branch = screen.getByRole("group", { name: "BRANCH" });
    expect(within(branch).getByText("Offline")).toBeTruthy();
    expect(within(branch).getByText(/allows DCS nothing yet/)).toBeTruthy();
    const store = screen.getByRole("group", { name: "STORE" });
    expect(within(store).getByText("DCS cannot read this kind of software yet.")).toBeTruthy();
    expect(within(store).queryByRole("button", { name: "Show companies" })).toBeNull();
  });

  it("claims nothing about the software of a computer that is off", () => {
    computers({ agents: [agent({ online: false })] });
    expect(screen.getByText("Offline")).toBeTruthy();
    expect(screen.queryByText("Ready")).toBeNull();
  });

  it("offers the companies open in Tally, and links the one DCS reads already", async () => {
    const props = computers();
    fireEvent.click(screen.getByRole("button", { name: "Show companies" }));
    const list = await screen.findByRole("list", { name: "Companies open in Tally" });
    expect(props.companies).toHaveBeenCalledWith("a1", "r1");
    expect(within(list).getByText("Books from 1 Apr 2023")).toBeTruthy();
    expect(within(list).getByRole("link", { name: "DCS reads it already" }).getAttribute("href")).toBe("/sources/s9");
    expect(within(list).queryByRole("button", { name: "Read Acme Exports" })).toBeNull();
  });

  it("makes a company a source and follows its first sync", async () => {
    const props = computers();
    fireEvent.click(screen.getByRole("button", { name: "Show companies" }));
    fireEvent.click(await screen.findByRole("button", { name: "Read Acme Traders" }));
    const form = screen.getByRole("form", { name: "Read Acme Traders" });
    fireEvent.change(within(form).getByLabelText("Name in DCS"), { target: { value: "" } });
    fireEvent.click(within(form).getByRole("button", { name: "Start reading" }));
    expect((await within(form).findByRole("alert")).textContent).toBe("Give the source a name.");
    expect(props.connect).not.toHaveBeenCalled();

    fireEvent.change(within(form).getByLabelText("Name in DCS"), { target: { value: "Head office" } });
    fireEvent.change(within(form).getByLabelText("Vouchers from (optional)"), { target: { value: "2024-04-01" } });
    fireEvent.click(within(form).getByRole("button", { name: "Start reading" }));
    await waitFor(() => expect(push).toHaveBeenCalledWith("/sources/s1/runs/r7"));
    expect(props.connect).toHaveBeenCalledWith({
      channel: "bridge",
      name: "Head office",
      agent_id: "a1",
      resource_id: "r1",
      company: { guid: "g1", name: "Acme Traders" },
      from_day: "2024-04-01",
    });
  });

  it("goes to the source when its first sync could not start", async () => {
    computers({ connect: vi.fn().mockResolvedValue({ ok: true, source: SOURCE }) });
    fireEvent.click(screen.getByRole("button", { name: "Show companies" }));
    fireEvent.click(await screen.findByRole("button", { name: "Read Acme Traders" }));
    fireEvent.click(screen.getByRole("button", { name: "Start reading" }));
    await waitFor(() => expect(push).toHaveBeenCalledWith("/sources/s1"));
  });

  it("leads to the source that reads the company, when someone was faster", async () => {
    computers({ connect: vi.fn().mockResolvedValue({ ok: false, error: "DCS reads this company already.", sourceId: "s5" }) });
    fireEvent.click(screen.getByRole("button", { name: "Show companies" }));
    fireEvent.click(await screen.findByRole("button", { name: "Read Acme Traders" }));
    fireEvent.click(screen.getByRole("button", { name: "Start reading" }));
    expect((await screen.findByRole("link", { name: "Open that source" })).getAttribute("href")).toBe("/sources/s5");
    expect(push).not.toHaveBeenCalled();
  });

  it("makes a folder a source, by the name its owner gave it", async () => {
    const folder = { id: "r3", adapter: "files" as const, label: "Busy exports", state: "ready" as const, engine: null };
    const props = computers({ agents: [agent({ resources: [folder] })] });
    expect(screen.queryByText("DCS cannot read this kind of software yet.")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Read Busy exports" }));
    const form = screen.getByRole("form", { name: "Read Busy exports" });
    expect(within(form).queryByLabelText("Vouchers from (optional)")).toBeNull();
    fireEvent.change(within(form).getByLabelText("Name in DCS"), { target: { value: " " } });
    fireEvent.click(within(form).getByRole("button", { name: "Start reading" }));
    expect((await within(form).findByRole("alert")).textContent).toBe("Give the source a name.");
    fireEvent.change(within(form).getByLabelText("Name in DCS"), { target: { value: "Busy" } });
    fireEvent.click(within(form).getByRole("button", { name: "Start reading" }));
    await waitFor(() => expect(push).toHaveBeenCalledWith("/sources/s1/runs/r7"));
    expect(props.connect).toHaveBeenCalledWith({ channel: "bridge", name: "Busy", agent_id: "a1", resource_id: "r3" });
  });

  it("makes a database a source, and leads to its tables: none is read unchosen", async () => {
    const shop = { id: "r4", adapter: "sql" as const, label: "Shop", state: "ready" as const, engine: "postgres" as const };
    const made = { ...SOURCE, bridge: { adapter: "sql", engine: "postgres", tables: [] } } as unknown as Source;
    const props = computers({
      agents: [agent({ resources: [shop, { ...shop, id: "r5", label: "Old shop", source_id: "s6" }] })],
      connect: vi.fn().mockResolvedValue({ ok: true, source: made }),
    });
    expect(screen.getAllByText("PostgreSQL")).toHaveLength(2);
    expect(screen.getByRole("link", { name: "DCS reads it already" }).getAttribute("href")).toBe("/sources/s6");
    fireEvent.click(screen.getByRole("button", { name: "Read Shop" }));
    const form = screen.getByRole("form", { name: "Read Shop" });
    expect(within(form).getByText(/you choose the ones it reads/)).toBeTruthy();
    expect(within(form).queryByText(/folder/)).toBeNull();
    fireEvent.click(within(form).getByRole("button", { name: "Choose its tables" }));
    await waitFor(() => expect(push).toHaveBeenCalledWith("/sources/s1?tab=streams"));
    expect(props.connect).toHaveBeenCalledWith({ channel: "bridge", name: "Shop", agent_id: "a1", resource_id: "r4" });
  });

  it("makes an Access file a source as it does a database", async () => {
    const file = { id: "r5", adapter: "odbc" as const, label: "billing.mdb", state: "ready" as const, engine: null };
    const made = { ...SOURCE, bridge: { adapter: "odbc", engine: "odbc", tables: [] } } as unknown as Source;
    const props = computers({ agents: [agent({ resources: [file] })], connect: vi.fn().mockResolvedValue({ ok: true, source: made }) });
    expect(screen.getByText("Access or ODBC data source")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Read billing.mdb" }));
    fireEvent.click(screen.getByRole("button", { name: "Choose its tables" }));
    await waitFor(() => expect(push).toHaveBeenCalledWith("/sources/s1?tab=streams"));
    expect(props.connect).toHaveBeenCalledWith({ channel: "bridge", name: "billing.mdb", agent_id: "a1", resource_id: "r5" });
  });

  it("links the folder that is read already, and offers a reader nothing", () => {
    const folder = { id: "r3", adapter: "report_spool" as const, label: "Day end", state: "unreachable" as const, engine: null };
    computers({ canWrite: false, agents: [agent({ resources: [{ ...folder, source_id: "s4" }, { ...folder, id: "r4", label: "Month end" }] })] });
    expect(screen.getByRole("link", { name: "DCS reads it already" }).getAttribute("href")).toBe("/sources/s4");
    expect(screen.getAllByText("Cannot be reached")).toHaveLength(2);
    expect(screen.queryAllByRole("button")).toEqual([]);
  });

  it("says why there are no companies to choose", async () => {
    computers({ companies: vi.fn().mockResolvedValue({ ok: true, answer: { companies: [], reason: "agent_offline", looking: false } }) });
    fireEvent.click(screen.getByRole("button", { name: "Show companies" }));
    expect(await screen.findByText("The computer is offline")).toBeTruthy();
    expect(screen.getByRole("button", { name: "Ask again" })).toBeTruthy();
  });

  it("removes a computer only when told twice", async () => {
    const props = computers();
    fireEvent.click(screen.getByRole("button", { name: "Remove this computer" }));
    expect(props.revoke).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Keep it" }));
    fireEvent.click(screen.getByRole("button", { name: "Remove this computer" }));
    fireEvent.click(screen.getByRole("button", { name: "Remove the computer" }));
    await waitFor(() => expect(props.revoke).toHaveBeenCalledWith("a1"));
  });

  it("lets a reader look, and nothing else", () => {
    computers({ canWrite: false });
    expect(screen.getByRole("group", { name: "ACCOUNTS-PC" })).toBeTruthy();
    expect(screen.queryAllByRole("button")).toEqual([]);
  });

  it("starts empty", () => {
    computers({ agents: [] });
    expect(screen.getByText("No computers paired yet")).toBeTruthy();
  });
});

describe("a source on a paired computer (S-08)", () => {
  const bridge: BridgeSource = {
    adapter: "tally",
    agent_id: "a1",
    resource_id: "r1",
    company: { guid: "g1", name: "Acme Traders" },
    from_day: "2024-04-01",
    machine: { hostname: "ACCOUNTS-PC", label: "Tally", online: true, paused: false, state: "ready" },
  };
  const places = [
    { agent_id: "a1", resource_id: "r1", label: "Tally on ACCOUNTS-PC" },
    { agent_id: "a2", resource_id: "r2", label: "Tally on SERVER" },
  ];

  it("is synced, with no sign-in to test", async () => {
    const sync = vi.fn().mockResolvedValue({ ok: true, runId: "r7" });
    render(<SyncControls sourceId="s1" channel="bridge" ready sync={sync} />);
    expect(screen.queryByRole("button", { name: "Test sign-in" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Sync now" }));
    await waitFor(() => expect(push).toHaveBeenCalledWith("/sources/s1/runs/r7"));
  });

  it("moves to another computer and another first day", async () => {
    const save = vi.fn().mockResolvedValue({ ok: true, source: SOURCE });
    render(<BridgeSettings sourceId="s1" bridge={bridge} places={places} canWrite save={save} />);
    const button = screen.getByRole("button", { name: "Save" }) as HTMLButtonElement;
    expect(button.disabled).toBe(true);
    fireEvent.change(screen.getByLabelText("Computer"), { target: { value: "a2/r2" } });
    fireEvent.change(screen.getByLabelText("Vouchers from"), { target: { value: "" } });
    fireEvent.click(button);
    expect(await screen.findByText("Saved. The next sync follows it.")).toBeTruthy();
    expect(save).toHaveBeenCalledWith("s1", { agent_id: "a2", resource_id: "r2", from_day: null });
    expect(button.disabled).toBe(true);
  });

  it("asks for a computer when its own is gone, and shows the API's words", async () => {
    const save = vi.fn().mockResolvedValue({ ok: false, error: "A sync is running." });
    render(<BridgeSettings sourceId="s1" bridge={{ ...bridge, machine: null }} places={places.slice(1)} canWrite save={save} />);
    const button = screen.getByRole("button", { name: "Save" }) as HTMLButtonElement;
    expect((screen.getByLabelText("Computer") as HTMLSelectElement).value).toBe("");
    fireEvent.change(screen.getByLabelText("Vouchers from"), { target: { value: "2023-04-01" } });
    expect(button.disabled).toBe(true); // nowhere to read it yet
    fireEvent.change(screen.getByLabelText("Computer"), { target: { value: "a2/r2" } });
    fireEvent.click(button);
    expect((await screen.findByRole("alert")).textContent).toBe("A sync is running.");
  });

  it("may read another folder, which has no first day", async () => {
    const save = vi.fn().mockResolvedValue({ ok: true, source: SOURCE });
    const folder = { ...bridge, adapter: "files", company: null, from_day: null };
    render(<BridgeSettings sourceId="s1" bridge={folder} places={places} canWrite save={save} />);
    expect(screen.queryByLabelText("Vouchers from")).toBeNull();
    fireEvent.change(screen.getByLabelText("Folder"), { target: { value: "a2/r2" } });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(await screen.findByText("Saved. The next sync follows it.")).toBeTruthy();
    expect(save).toHaveBeenCalledWith("s1", { agent_id: "a2", resource_id: "r2", from_day: null });
  });

  it("may read a database elsewhere, in words of its own", () => {
    const shop = { ...bridge, adapter: "sql", engine: "postgres", tables: [], company: null, from_day: null };
    render(<BridgeSettings sourceId="s1" bridge={{ ...shop, machine: null }} places={places.slice(1)} canWrite save={vi.fn()} />);
    expect(screen.queryByLabelText("Vouchers from")).toBeNull();
    expect(screen.getByRole("option", { name: "Choose a database" })).toBeTruthy();
    expect(screen.getByText(/reads the chosen tables whole once/)).toBeTruthy();
    expect(screen.queryByText(/Tally\b(?! on)|folder/)).toBeNull();
  });

  it("may read an Access file elsewhere", () => {
    const file = { ...bridge, adapter: "odbc", engine: "odbc", tables: [], company: null, from_day: null };
    render(<BridgeSettings sourceId="s1" bridge={{ ...file, machine: null }} places={places.slice(1)} canWrite save={vi.fn()} />);
    expect(screen.getByLabelText("Access file or data source")).toBeTruthy();
    expect(screen.queryByText(/Tally\b(?! on)|folder/)).toBeNull();
  });

  it("cannot be changed by a reader", () => {
    render(<BridgeSettings sourceId="s1" bridge={bridge} places={places} canWrite={false} save={vi.fn()} />);
    expect((screen.getByLabelText("Computer") as HTMLSelectElement).disabled).toBe(true);
    expect(screen.queryByRole("button")).toBeNull();
  });
});
