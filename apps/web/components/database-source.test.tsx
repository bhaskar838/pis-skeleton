import { readFileSync } from "node:fs";
import { resolve } from "node:path";

import type { Connector, DatabaseSource, Source, SourceTable, SourceTables, TableChoice } from "@dcs/api-client";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import { SyncControls } from "./sources/api-source-controls";
import { ConnectDatabase, type ConnectDatabaseProps } from "./sources/connect-database";
import { DatabaseConnection, type DatabaseConnectionProps, type DatabasePatch } from "./sources/database-connection";
import { DatabaseTables, type DatabaseTablesProps } from "./sources/database-tables";

const push = vi.fn();
vi.mock("next/navigation", () => ({ useRouter: () => ({ push, refresh: vi.fn() }) }));

const POSTGRES: Connector = {
  connector: "postgres",
  version: "1.0.0",
  auth: [
    {
      type: "basic",
      fields: [
        { name: "user", title: "User", secret: false, pattern: "^[A-Za-z_][A-Za-z0-9_$]{0,62}$", max_length: 63 },
        { name: "password", title: "Password", secret: true, max_length: 1024 },
      ],
      help: "The read-only user the snippet makes.",
    },
  ],
  config_schema: {
    type: "object",
    properties: {
      host: { type: "string", title: "Host", format: "hostname", maxLength: 253 },
      port: { type: "integer", title: "Port", minimum: 1, maximum: 65535, default: 5432 },
      database: { type: "string", title: "Database", maxLength: 63 },
    },
    required: ["host", "port", "database"],
    additionalProperties: false,
  },
  hosts: ["host"],
  streams: [],
  database: {
    engine: "postgres",
    namespace: "schema",
    transport: "tls",
    networks: ["direct", "ssh", "bridge"],
    addresses: ["13.232.10.20", "13.232.10.32/28"],
    snippet: {
      language: "sql",
      text: "CREATE ROLE {{user}} LOGIN PASSWORD '{{password}}';\nGRANT USAGE ON SCHEMA {{namespace}} TO {{user}};",
      help: "Run it as the database's owner.",
    },
  },
};

function table(stream: string, extra: Partial<SourceTable> = {}): SourceTable {
  return {
    stream,
    title: `public.${stream}`,
    namespace: "public",
    kind: "table",
    key: ["id"],
    cursors: ["updated_at"],
    estimated_rows: 1200,
    column_count: 3,
    choice: null,
    ...extra,
  };
}

function held(extra: Partial<SourceTables> = {}): SourceTables {
  return {
    tables: [table("orders"), table("day_book", { key: [], cursors: ["day"], estimated_rows: null })],
    left_out: 0,
    found_at: "2026-12-24T09:00:00Z",
    looked_at: "2026-12-24T09:00:00Z",
    reason: null,
    ...extra,
  };
}

function source(tables: TableChoice[] = [], extra: Partial<Source> = {}): Source {
  return {
    id: "d1",
    name: "Shop",
    channel: "database",
    status: "active",
    created_at: "2026-12-24T09:00:00Z",
    files: 0,
    runs: 0,
    rows: 0,
    problems: 0,
    last_success_at: null,
    last_run: null,
    database: {
      connector: "postgres",
      auth_type: "basic",
      settings: { host: "db.example.com", port: 5432, database: "shop" },
      tables,
      tls: { mode: "public", check_name: true, certificates: [] },
      credential: true,
      credential_updated_at: "2026-12-24T09:00:00Z",
    },
    ...extra,
  };
}

const COLUMNS = [
  { name: "day", type: "DATE", nullable: false, cursor: true },
  { name: "shop", type: "TEXT", nullable: false, cursor: false },
];

function tables(over: Partial<DatabaseTablesProps> = {}) {
  const look = vi.fn(async () => ({ ok: true as const, tables: held(), looking: false }));
  const found = vi.fn(async () => ({ ok: true as const, tables: held(), looking: false }));
  const columns = vi.fn(async (_id: string, stream: string) => ({ ok: true as const, table: { ...table(stream), columns: COLUMNS } }));
  const save = vi.fn(async (_id: string, patch: { tables: TableChoice[] }) => ({ ok: true as const, source: source(patch.tables) }));
  const props: DatabaseTablesProps = { sourceId: "d1", initial: held(), chosen: [], canWrite: true, look, found, columns, save, ...over };
  render(<DatabaseTables {...props} />);
  return { look, found, columns, save };
}

describe("DatabaseTables", () => {
  it("saves the chosen tables and how each is read", async () => {
    const { save } = tables();
    const button = screen.getByRole("button", { name: "Save tables" });
    expect(button).toBeDisabled(); // nothing changed yet
    fireEvent.click(screen.getByLabelText("public.orders"));
    expect(screen.getByLabelText("Each sync reads")).toHaveValue("updated_at"); // proposed, and the owner's to change
    fireEvent.click(screen.getByLabelText("public.day_book"));
    expect(screen.getByText(/this table has no key/)).toBeInTheDocument();
    fireEvent.click(button);
    expect(await screen.findByText("Saved. The next sync reads these tables.")).toBeInTheDocument();
    expect(save).toHaveBeenCalledWith("d1", {
      tables: [
        { stream: "day_book", cursor: null, key: [] },
        { stream: "orders", cursor: "updated_at", key: [] },
      ],
    });
    await waitFor(() => expect(button).toBeDisabled());
  });

  it("reads a table whole when its owner says so", async () => {
    const { save } = tables({ chosen: [{ stream: "orders", cursor: "updated_at", key: [] }] });
    fireEvent.change(screen.getByLabelText("Each sync reads"), { target: { value: "" } });
    fireEvent.click(screen.getByRole("button", { name: "Save tables" }));
    await waitFor(() => expect(save).toHaveBeenCalledWith("d1", { tables: [{ stream: "orders", cursor: null, key: [] }] }));
  });

  it("lets the owner name the key of a table without one, and then read only its changes", async () => {
    const { save, columns } = tables({ chosen: [{ stream: "day_book", cursor: null, key: [] }] });
    expect(screen.queryByLabelText("Each sync reads")).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Columns of public.day_book" }));
    fireEvent.click(await screen.findByLabelText("shop identifies a row"));
    fireEvent.click(screen.getByLabelText("day identifies a row"));
    fireEvent.change(screen.getByLabelText("Each sync reads"), { target: { value: "day" } });
    fireEvent.click(screen.getByRole("button", { name: "Save tables" }));
    await waitFor(() => expect(save).toHaveBeenCalledWith("d1", { tables: [{ stream: "day_book", cursor: "day", key: ["day", "shop"] }] }));
    expect(columns).toHaveBeenCalledTimes(1);
  });

  it("shows the API's refusal and keeps what was chosen", async () => {
    const save = vi.fn(async () => ({ ok: false as const, error: "A table does not fit." }));
    tables({ save });
    fireEvent.click(screen.getByLabelText("public.orders"));
    fireEvent.click(screen.getByRole("button", { name: "Save tables" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("A table does not fit.");
    expect(screen.getByLabelText("public.orders")).toBeChecked();
  });

  it("looks again, and says why a look failed while the list before stays", async () => {
    const look = vi.fn(async () => ({
      ok: true as const,
      tables: held({ looked_at: "2026-12-24T10:00:00Z", reason: "unauthorized" }),
      looking: false,
    }));
    tables({ look });
    fireEvent.click(screen.getByRole("button", { name: "Look again" }));
    expect(await screen.findByText("The database refused the sign-in")).toBeInTheDocument();
    expect(screen.getByText(/those DCS found before/)).toBeInTheDocument();
    expect(screen.getByLabelText("public.orders")).toBeInTheDocument();
  });

  it("speaks of the computer where one there reads the database (ADR-0178)", async () => {
    const away = held({ tables: [], reason: "agent_offline" });
    const look = vi.fn(async () => ({ ok: true as const, tables: away, looking: false }));
    const saved = { ...source(), channel: "bridge", database: null, bridge: { adapter: "sql", tables: [{ stream: "orders", cursor: null, key: [] }] } };
    const save = vi.fn(async () => ({ ok: true as const, source: saved as unknown as Source }));
    tables({ office: "sql", connector: undefined, look, save });
    fireEvent.click(screen.getByLabelText("public.orders"));
    fireEvent.click(screen.getByRole("button", { name: "Save tables" }));
    expect(await screen.findByText("Saved. The next sync reads these tables.")).toBeInTheDocument();
    expect(screen.getByLabelText("Each sync reads")).toHaveValue(""); // as DCS keeps it, not as it was sent

    await press("Look again");
    expect(await screen.findByText("The computer is offline")).toBeInTheDocument();
    expect(screen.getByText(/The computer found no table/)).toBeInTheDocument();
    expect(screen.queryByText(/GRANT/)).not.toBeInTheDocument();
  });

  it("and of the file or the driver, where one of those is read (ADR-0180)", async () => {
    const look = vi.fn(async () => ({ ok: true as const, tables: held({ tables: [], reason: "driver_missing" }), looking: false }));
    tables({ office: "odbc", connector: undefined, initial: held({ tables: [] }), look });
    expect(screen.getByText(/this is the right file or data source/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Look again" }));
    expect(await screen.findByText(/Access Database Engine/)).toBeInTheDocument();
  });

  it("follows a look that outlasts its request", async () => {
    vi.useFakeTimers();
    try {
      const none = held({ tables: [], found_at: null, looked_at: null });
      const look = vi.fn(async () => ({ ok: true as const, tables: none, looking: true }));
      const found = vi
        .fn()
        .mockResolvedValueOnce({ ok: true, tables: none, looking: false })
        .mockResolvedValueOnce({ ok: true, tables: held(), looking: false });
      tables({ initial: null, lookFirst: true, look, found, pollMs: 1000 });
      await act(async () => vi.advanceTimersByTimeAsync(0));
      expect(screen.getByRole("status")).toHaveTextContent(/large database/);
      await act(async () => vi.advanceTimersByTimeAsync(1000));
      expect(screen.queryByLabelText("public.orders")).not.toBeInTheDocument();
      await act(async () => vi.advanceTimersByTimeAsync(1000));
      expect(screen.getByLabelText("public.orders")).toBeInTheDocument();
      await act(async () => vi.advanceTimersByTimeAsync(5000));
      expect(found).toHaveBeenCalledTimes(2); // and then it stops asking
      expect(look).toHaveBeenCalledTimes(1);
    } finally {
      vi.useRealTimers();
    }
  });

  it("stops following a look that never ends", async () => {
    vi.useFakeTimers();
    try {
      const none = held({ tables: [], found_at: null, looked_at: null });
      const look = vi.fn(async () => ({ ok: true as const, tables: none, looking: true }));
      const found = vi.fn(async () => ({ ok: true as const, tables: none, looking: false }));
      tables({ initial: null, lookFirst: true, look, found, pollMs: 1000, polls: 2 });
      await act(async () => vi.advanceTimersByTimeAsync(0));
      await act(async () => vi.advanceTimersByTimeAsync(5000));
      expect(screen.getByRole("alert")).toHaveTextContent(/still reading the database's tables/);
      expect(found).toHaveBeenCalledTimes(2);
    } finally {
      vi.useRealTimers();
    }
  });

  it("keeps a chosen table the database no longer has until the owner drops it", async () => {
    const { save } = tables({
      chosen: [
        { stream: "orders", cursor: "updated_at", key: [] },
        { stream: "old_orders", cursor: null, key: [] },
      ],
    });
    expect(screen.getByText(/not in the database when DCS last looked/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Stop reading old_orders" }));
    fireEvent.click(screen.getByRole("button", { name: "Save tables" }));
    await waitFor(() => expect(save).toHaveBeenCalledWith("d1", { tables: [{ stream: "orders", cursor: "updated_at", key: [] }] }));
  });

  it("draws a hundred tables at most and finds the others by name", () => {
    const many = Array.from({ length: 250 }, (_, i) => table(`t_${i}`));
    tables({ initial: held({ tables: many, left_out: 3 }), chosen: [{ stream: "t_249", cursor: null, key: [] }] });
    const list = screen.getByRole("list", { name: "Tables" });
    expect(within(list).getAllByRole("listitem")).toHaveLength(100);
    expect(screen.getByText(/Showing 100 of 250/)).toBeInTheDocument();
    expect(screen.getByText(/3 more tables are not listed/)).toBeInTheDocument();
    const find = screen.getByRole("searchbox", { name: "Find a table" }); // a label lookup is slow over 100 rows
    fireEvent.change(find, { target: { value: "t_24" } });
    expect(within(list).getAllByRole("listitem")).toHaveLength(11);
    fireEvent.click(screen.getByLabelText("Only the chosen ones"));
    expect(within(list).getAllByRole("listitem")).toHaveLength(1);
    fireEvent.change(find, { target: { value: "nothing" } });
    expect(screen.getByText("No table matches.")).toBeInTheDocument();
  });

  it("chooses no more than one source may read", () => {
    const many = Array.from({ length: 201 }, (_, i) => table(`t_${i}`));
    const chosen = many.slice(1).map((t) => ({ stream: t.stream, cursor: null, key: [] }));
    tables({ initial: held({ tables: many }), chosen });
    expect(document.getElementById("table-t_0")).toBeDisabled();
    expect(document.getElementById("table-t_1")).toBeEnabled(); // a chosen one may still be dropped
    expect(screen.getByText(/at most 200 tables/)).toBeInTheDocument();
  });

  it("says when the database shows its user no table", () => {
    tables({ initial: held({ tables: [] }) });
    expect(screen.getByText(/found no table its user may read/)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Save tables" })).not.toBeInTheDocument();
  });
});

/** A connector this release ships, as the API answers it. */
function shipped(id: string): Connector {
  const path = resolve(__dirname, `../../../connectors/${id}/src/dcs_connector_${id}/spec.json`);
  const spec = JSON.parse(readFileSync(path, "utf8")) as Connector;
  const database = spec.database as NonNullable<Connector["database"]>;
  return { ...spec, hosts: spec.hosts ?? [], database: { ...database, addresses: [] } };
}

const HOST_KEY = { algorithm: "ssh-ed25519", fingerprint: "SHA256:abcDEF123", key: "ssh-ed25519 AAAAhost" };
const CERTIFICATE = {
  subject: "db.example.com",
  issuer: "db.example.com",
  names: ["db.example.com"],
  sha256: "0a1b2c",
  not_before: "2026-01-01T00:00:00Z",
  not_after: "2027-01-01T00:00:00Z",
  self_signed: true,
};
const PEM = "-----BEGIN CERTIFICATE-----\nMIIB\n-----END CERTIFICATE-----";

/** A source as the API keeps one: what a body or a patch says, with DCS's own keys made where they are needed. */
class Kept {
  made = 0;
  database: DatabaseSource;

  constructor(database: Partial<DatabaseSource> = {}) {
    this.database = { ...(source().database as DatabaseSource), ...database };
  }

  key(): Source {
    this.made += 1;
    const { ssh, auth_type } = this.database;
    if (ssh) this.database = { ...this.database, ssh: { ...ssh, ...this.line(this.database.settings) } };
    else if (auth_type === "generated_key_pair") this.database = { ...this.database, public_key: `MIIBkey${this.made}` };
    return this.source();
  }

  line(settings: Record<string, unknown>) {
    const key = `ssh-ed25519 AAAAkey${this.made}`;
    return { public_key: key, authorized_key: `restrict,permitopen="${settings.host}:${settings.port}" ${key} dcs` };
  }

  keep(body: DatabasePatch & { auth_type?: string }): Source {
    const before = this.database;
    const settings = body.settings ?? before.settings;
    let ssh = before.ssh ?? null;
    if (body.ssh?.mode === "direct") ssh = null;
    else if (body.ssh) {
      if (!ssh) this.made += 1;
      const same = ssh?.host === body.ssh.host && ssh?.port === body.ssh.port;
      const confirmed = body.ssh.host_key ? HOST_KEY : same ? (ssh?.host_key ?? null) : null;
      ssh = { host: body.ssh.host ?? "", port: body.ssh.port, user: body.ssh.user ?? "", host_key: confirmed, public_key: null, authorized_key: null };
    }
    if (ssh) ssh = { ...ssh, ...this.line(settings) };
    const tls = body.tls ? { mode: body.tls.mode, check_name: body.tls.check_name, certificates: body.tls.mode === "public" ? [] : [CERTIFICATE] } : before.tls;
    this.database = { ...before, auth_type: body.auth_type ?? before.auth_type, settings, ssh, tls, tables: body.tables ?? before.tables };
    if (this.database.auth_type === "generated_key_pair" && !this.database.public_key) this.key();
    return this.source();
  }

  source(): Source {
    return source([], { database: this.database });
  }
}

const NONE = {
  connect: vi.fn(),
  check: vi.fn(),
  save: vi.fn(),
  look: vi.fn(),
  found: vi.fn(),
  columns: vi.fn(),
  sync: vi.fn(),
  certificate: vi.fn(),
  hostKey: vi.fn(),
  newKey: vi.fn(),
  startSignIn: vi.fn(),
};

/** The servers' side, for both pages. */
function servers(kept: Kept) {
  return {
    save: vi.fn(async (_id: string, patch: DatabasePatch) => ({ ok: true as const, source: kept.keep(patch) })),
    certificate: vi.fn(async () => ({ ok: true as const, shown: { ok: true, reason: null, certificate: CERTIFICATE, pem: PEM, can_pin: true } })),
    hostKey: vi.fn(async () => ({ ok: true as const, shown: { ok: true, reason: null, host_key: HOST_KEY } })),
    newKey: vi.fn(async () => ({ ok: true as const, source: kept.key() })),
    startSignIn: vi.fn(async () => ({ ok: true as const, url: "https://accounts.google.com/o/oauth2" })),
  };
}

function type(label: string, value: string) {
  fireEvent.change(screen.getByLabelText(new RegExp(`^${label}`)), { target: { value } });
}

/** Presses a button once it can be pressed: a page shows an answer a moment before its buttons work again. */
const press = async (name: string) => {
  await waitFor(() => expect(screen.getByRole("button", { name })).toBeEnabled());
  fireEvent.click(screen.getByRole("button", { name }));
};

describe("ConnectDatabase", () => {
  function setup(answers: { ok: boolean; reason: string | null }[] = [{ ok: true, reason: null }], connector = POSTGRES) {
    const kept = new Kept();
    const side = servers(kept);
    const connect = vi.fn(async (body: DatabasePatch & { auth_type?: string }) => ({ ok: true as const, source: kept.keep(body) }));
    const check = vi.fn(async () => ({ ok: true as const, check: answers.shift() ?? { ok: true, reason: null } }));
    const look = vi.fn(async () => ({ ok: true as const, tables: held(), looking: false }));
    const sync = vi.fn(async () => ({ ok: true as const, runId: "r1" }));
    const navigate = vi.fn();
    const props = { ...NONE, ...side, connect, check, look, sync, navigate } as unknown as Omit<ConnectDatabaseProps, "connector">;
    render(<ConnectDatabase connector={connector} {...props} />);
    return { connect, check, look, sync, navigate, ...side };
  }

  it("fills the snippet in as the owner types, hiding the password it copies", async () => {
    setup();
    const writeText = vi.fn(async () => undefined);
    Object.defineProperty(navigator, "clipboard", { value: { writeText }, configurable: true });
    expect(screen.getByLabelText("User")).toHaveValue("dcs_reader");
    expect(screen.getByLabelText(/^Port/)).toHaveValue(5432);
    expect(screen.getByTestId("snippet")).toHaveTextContent(`CREATE ROLE "dcs_reader" LOGIN PASSWORD '<password>';`);
    fireEvent.click(screen.getByRole("button", { name: "Make a strong password" }));
    const password = (screen.getByLabelText("Password") as HTMLInputElement).value;
    expect(password).toMatch(/^[A-Za-z0-9]{30}$/);
    expect(screen.getByTestId("snippet")).not.toHaveTextContent(password);
    fireEvent.click(screen.getByRole("button", { name: "Copy these lines" }));
    expect(await screen.findByText("Copied")).toBeInTheDocument();
    expect(writeText).toHaveBeenCalledWith(
      `CREATE ROLE "dcs_reader" LOGIN PASSWORD '${password}';\nGRANT USAGE ON SCHEMA "public" TO "dcs_reader";`,
    );
    fireEvent.click(screen.getByRole("button", { name: "Show the password" }));
    expect(screen.getByTestId("snippet")).toHaveTextContent(password);
    fireEvent.change(screen.getByLabelText("Schema to read"), { target: { value: "sales" } });
    expect(screen.getByTestId("snippet")).toHaveTextContent('ON SCHEMA "sales"');
  });

  it("asks for no schema where a database has none", () => {
    const text = "CREATE USER {{user}}@'%' IDENTIFIED BY '{{password}}';\nGRANT SELECT ON {{database}}.* TO {{user}}@'%';";
    const fixed = POSTGRES.database as NonNullable<Connector["database"]>;
    const database = { ...fixed, engine: "mysql" as const, namespace: "database" as const, snippet: { language: "sql" as const, text } };
    render(<ConnectDatabase connector={{ ...POSTGRES, connector: "mysql", database }} {...NONE} />);
    type("Database", "shop");
    expect(screen.getByTestId("snippet")).toHaveTextContent("GRANT SELECT ON `shop`.* TO `dcs_reader`@'%';");
    expect(screen.queryByLabelText(/to read$/)).not.toBeInTheDocument();
  });

  it("names the addresses to let in, or says there are none", async () => {
    setup();
    const writeText = vi.fn(async () => undefined);
    Object.defineProperty(navigator, "clipboard", { value: { writeText }, configurable: true });
    const addresses = within(screen.getByRole("region", { name: "Let DCS in" }));
    expect(addresses.getAllByRole("listitem").map((li) => li.textContent)).toEqual(["13.232.10.20", "13.232.10.32/28"]);
    fireEvent.click(addresses.getByRole("button", { name: "Copy the addresses" }));
    expect(await screen.findByText("Copied")).toBeInTheDocument();
    expect(writeText).toHaveBeenCalledWith("13.232.10.20\n13.232.10.32/28");
  });

  it("does not ask for a database to be opened to everyone", () => {
    const fixed = POSTGRES.database as NonNullable<Connector["database"]>;
    const connector = { ...POSTGRES, database: { ...fixed, addresses: [] } };
    render(<ConnectDatabase connector={connector} {...NONE} />);
    expect(screen.getByText(/no fixed address in your region yet/)).toHaveTextContent("Do not open your database to the whole internet");
    expect(screen.queryByRole("region", { name: "Let DCS in" })).not.toBeInTheDocument();
  });

  it("checks the form before sending anything", async () => {
    const { connect } = setup();
    fireEvent.click(screen.getByRole("button", { name: "Connect and test" }));
    expect(await screen.findAllByText(/Required/)).not.toHaveLength(0);
    expect(connect).not.toHaveBeenCalled();
  });

  it("connects, forgets the password, finds the tables, saves the chosen ones and syncs", async () => {
    const { connect, look, save, sync } = setup();
    type("Host", "db.example.com");
    type("Database", "shop");
    type("Password", "s3cret");
    fireEvent.click(screen.getByRole("button", { name: "Connect and test" }));
    expect(await screen.findByText("Signed in: DCS can read your database.")).toBeInTheDocument();
    expect(connect).toHaveBeenCalledWith({
      channel: "database",
      connector: "postgres",
      auth_type: "basic",
      name: "PostgreSQL",
      settings: { host: "db.example.com", port: 5432, database: "shop" },
      credentials: { user: "dcs_reader", password: "s3cret" },
    });
    expect(document.body.innerHTML).not.toContain("s3cret");
    const orders = await screen.findByLabelText("public.orders");
    expect(look).toHaveBeenCalledTimes(1);
    const syncNow = screen.getByRole("button", { name: "Sync now" });
    expect(syncNow).toBeDisabled(); // no table is chosen yet
    fireEvent.click(orders);
    fireEvent.click(screen.getByRole("button", { name: "Save tables" }));
    await waitFor(() => expect(syncNow).toBeEnabled());
    expect(save).toHaveBeenCalledWith("d1", { tables: [{ stream: "orders", cursor: "updated_at", key: [] }] });
    fireEvent.click(syncNow);
    await waitFor(() => expect(push).toHaveBeenCalledWith("/sources/d1/runs/r1"));
    expect(sync).toHaveBeenCalledWith("d1");
  });

  it("asks for the user and password again before they go to another host", async () => {
    const { save } = setup([{ ok: false, reason: "unreachable" }, { ok: true, reason: null }]);
    type("Host", "db.exmaple.com");
    type("Database", "shop");
    type("Password", "s3cret");
    fireEvent.click(screen.getByRole("button", { name: "Connect and test" }));
    const again = () => screen.findByRole("button", { name: "Save and test again" });
    await again();
    expect(screen.getByText(/Leave this empty to keep/)).toBeInTheDocument();
    type("Host", "db.other.example");
    expect(screen.getByText(/This is another host/)).toBeInTheDocument();
    fireEvent.click(await again());
    expect(await screen.findAllByText("Required.")).toHaveLength(2);
    expect(save).not.toHaveBeenCalled();
    type("User", "dcs_reader");
    type("Password", "s3cret");
    fireEvent.click(await again());
    expect(await screen.findByText("Signed in: DCS can read your database.")).toBeInTheDocument();
    expect(save).toHaveBeenCalledWith("d1", {
      settings: { host: "db.other.example", port: 5432, database: "shop" },
      credentials: { user: "dcs_reader", password: "s3cret" },
    });
  });

  it("corrects the settings after a refusal, keeping the password DCS holds unless it is typed again", async () => {
    const { save, check, look } = setup([
      { ok: false, reason: "tls_failed" },
      { ok: false, reason: "unauthorized" },
      { ok: true, reason: null },
    ]);
    type("Host", "db.example.com");
    type("Database", "shop");
    type("Password", "s3cret");
    fireEvent.click(screen.getByRole("button", { name: "Connect and test" }));
    expect(await screen.findByText("The connection could not be secured")).toBeInTheDocument();
    expect(look).not.toHaveBeenCalled();
    const again = () => screen.findByRole("button", { name: "Save and test again" }); // "Saving…" until then
    await again();
    type("Port", "6432");
    fireEvent.click(await again());
    expect(await screen.findByText("The database refused the sign-in")).toBeInTheDocument();
    expect(save).toHaveBeenLastCalledWith("d1", { settings: { host: "db.example.com", port: 6432, database: "shop" } });
    await again();
    type("Password", "n3w");
    fireEvent.click(await again());
    expect(await screen.findByText("Required.")).toBeInTheDocument(); // the user goes with the password
    type("User", "dcs_reader");
    fireEvent.click(await again());
    expect(await screen.findByText("Signed in: DCS can read your database.")).toBeInTheDocument();
    expect(save).toHaveBeenLastCalledWith("d1", {
      settings: { host: "db.example.com", port: 6432, database: "shop" },
      credentials: { user: "dcs_reader", password: "n3w" },
    });
    expect(check).toHaveBeenCalledTimes(3);
  });

  it("shows the API's refusal to connect", async () => {
    const connect = vi.fn(async () => ({ ok: false as const, error: "Another source already has this name." }));
    render(<ConnectDatabase connector={POSTGRES} {...NONE} connect={connect} />);
    type("Host", "db.example.com");
    type("Database", "shop");
    type("Password", "s3cret");
    fireEvent.click(screen.getByRole("button", { name: "Connect and test" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Another source already has this name.");
  });

  it("goes through an SSH server once DCS's line is there and its owner has confirmed the server", async () => {
    const { connect, check, hostKey, save } = setup();
    expect(screen.queryByLabelText(/^SSH server/)).not.toBeInTheDocument();
    fireEvent.click(screen.getByLabelText("Through an SSH server of mine"));
    expect(screen.queryByLabelText("A public authority")).not.toBeInTheDocument(); // behind it, nothing to check yet
    expect(screen.getByText(/The database itself stays closed to the internet/)).toBeInTheDocument();
    type("Host", "127.0.0.1");
    type("Database", "shop");
    type("Password", "s3cret");
    await press("Continue");
    expect(screen.getByText("Required.")).toBeInTheDocument(); // the server's name
    expect(connect).not.toHaveBeenCalled();
    type("SSH server", "bastion.example.com");
    await press("Continue");
    expect(await screen.findByLabelText("Line for authorized_keys")).toHaveTextContent('permitopen="127.0.0.1:5432" ssh-ed25519 AAAAkey1 dcs');
    expect(connect).toHaveBeenCalledWith({
      channel: "database",
      connector: "postgres",
      auth_type: "basic",
      name: "PostgreSQL",
      settings: { host: "127.0.0.1", port: 5432, database: "shop" },
      credentials: { user: "dcs_reader", password: "s3cret" },
      ssh: { mode: "tunnel", host: "bastion.example.com", port: 22, user: "dcs" },
    });
    expect(document.body.innerHTML).not.toContain("s3cret");
    expect(check).not.toHaveBeenCalled();
    expect(screen.getByRole("button", { name: "Test the sign-in" })).toBeDisabled(); // DCS signs in to no stranger
    await press("Show the server's host key");
    expect(await screen.findByText("SHA256:abcDEF123")).toBeInTheDocument();
    expect(screen.getByLabelText("Command that prints the fingerprint")).toHaveTextContent("ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub");
    expect(hostKey).toHaveBeenCalledWith("d1");
    await press("It is the same: confirm");
    expect(await screen.findByText(/You confirmed its host key/)).toBeInTheDocument();
    expect(save).toHaveBeenCalledWith("d1", {
      ssh: { mode: "tunnel", host: "bastion.example.com", port: 22, user: "dcs", host_key: "ssh-ed25519 AAAAhost" },
    });
    await press("Test the sign-in");
    expect(await screen.findByText("Signed in: DCS can read your database.")).toBeInTheDocument();
    expect(await screen.findByLabelText("public.orders")).toBeInTheDocument();
  });

  it("turns to an SSH server when the database cannot be reached, with the password typed again", async () => {
    const { save, check } = setup([{ ok: false, reason: "unreachable" }]);
    type("Host", "db.example.com");
    type("Database", "shop");
    type("Password", "s3cret");
    await press("Connect and test");
    expect(await screen.findByText(/reached through an SSH server of yours/)).toBeInTheDocument();
    await waitFor(() => expect(screen.getByLabelText("Through an SSH server of mine")).toBeEnabled());
    fireEvent.click(screen.getByLabelText("Through an SSH server of mine"));
    expect(screen.getByText(/This is another host/)).toBeInTheDocument();
    type("SSH server", "bastion.example.com");
    type("User", "dcs_reader");
    type("Password", "s3cret");
    await press("Save and test again");
    expect(await screen.findByLabelText("Line for authorized_keys")).toBeInTheDocument();
    expect(save).toHaveBeenCalledWith("d1", {
      settings: { host: "db.example.com", port: 5432, database: "shop" },
      ssh: { mode: "tunnel", host: "bastion.example.com", port: 22, user: "dcs" },
      credentials: { user: "dcs_reader", password: "s3cret" },
    });
    expect(check).toHaveBeenCalledTimes(1); // the owner has the line to place first
  });

  it("trusts a server by its owner's authority, and sends no private key", async () => {
    const { connect } = setup();
    type("Host", "db.example.com");
    type("Database", "shop");
    type("Password", "s3cret");
    fireEvent.click(screen.getByLabelText("An authority of my own, or my provider's"));
    type("Your authority's certificate", `${PEM}\n-----BEGIN PRIVATE KEY-----`);
    await press("Connect and test");
    expect(screen.getByText(/private key. Nothing was sent/)).toBeInTheDocument();
    expect(connect).not.toHaveBeenCalled();
    const file = new File([PEM], "ca.pem");
    file.slice = () => ({ text: async () => PEM }) as unknown as Blob; // jsdom's blobs have no text()
    fireEvent.change(screen.getByLabelText("Or choose its file"), { target: { files: [file] } });
    await waitFor(() => expect(screen.getByLabelText(/^Your authority's certificate/)).toHaveValue(PEM));
    fireEvent.click(screen.getByLabelText("The server's certificate does not name its host"));
    await press("Connect and test");
    await waitFor(() => expect(connect).toHaveBeenCalledWith(expect.objectContaining({ tls: { mode: "ca", certificate: PEM, check_name: false } })));
  });

  it("shows a certificate DCS cannot trust, and trusts it once its owner says so", async () => {
    const { save, certificate } = setup([{ ok: false, reason: "tls_failed" }, { ok: true, reason: null }]);
    type("Host", "db.example.com");
    type("Database", "shop");
    type("Password", "s3cret");
    await press("Connect and test");
    expect(await screen.findByText("The connection could not be secured")).toBeInTheDocument();
    await waitFor(() => expect(screen.getByLabelText("This one certificate")).toBeEnabled());
    fireEvent.click(screen.getByLabelText("This one certificate"));
    await press("Look at the server's certificate");
    expect(await screen.findByText("0A:1B:2C")).toBeInTheDocument();
    expect(certificate).toHaveBeenCalledWith("d1");
    await press("It is the same: trust it");
    expect(await screen.findByText("Signed in: DCS can read your database.")).toBeInTheDocument();
    expect(save).toHaveBeenCalledWith("d1", { tls: { mode: "pinned", certificate: PEM, check_name: true } });
  });

  it("gives Snowflake the key DCS made, and signs in once the lines have run", async () => {
    const { connect, check, newKey } = setup([{ ok: false, reason: "unauthorized" }, { ok: true, reason: null }], shipped("snowflake"));
    expect(screen.queryByLabelText("Through an SSH server of mine")).not.toBeInTheDocument();
    expect(screen.queryByText("The server's certificate")).not.toBeInTheDocument();
    expect(screen.getByLabelText(/^User/)).toHaveValue("DCS_READER");
    type("Account identifier", "ACME-ANALYTICS");
    type("Database", "Sales 2026");
    await press("Continue");
    const lines = await screen.findByLabelText("Lines that let DCS in");
    expect(lines).toHaveTextContent("CREATE USER IF NOT EXISTS DCS_READER TYPE = SERVICE");
    expect(lines).toHaveTextContent('GRANT USAGE ON DATABASE "Sales 2026" TO ROLE DCS_READER;');
    expect(lines).toHaveTextContent("SET RSA_PUBLIC_KEY = 'MIIBkey1';");
    expect(connect).toHaveBeenCalledWith({
      channel: "database",
      connector: "snowflake",
      auth_type: "generated_key_pair",
      name: "Snowflake",
      settings: { account: "ACME-ANALYTICS", database: "Sales 2026", user: "DCS_READER" },
    });
    expect(check).not.toHaveBeenCalled();
    await press("Test the sign-in");
    expect(await screen.findByText("The warehouse refused the sign-in")).toBeInTheDocument();
    expect(screen.queryByLabelText("Password")).not.toBeInTheDocument();
    await waitFor(() => expect(screen.getByRole("button", { name: "Make a new key" })).toBeEnabled());
    await press("Make a new key");
    expect(newKey).not.toHaveBeenCalled(); // asked first: the old one stops working
    await press("Make the new key");
    await waitFor(() => expect(screen.getByLabelText("Lines that let DCS in")).toHaveTextContent("'MIIBkey2'"));
    await press("Test the sign-in");
    expect(await screen.findByText("Signed in: DCS can read your warehouse.")).toBeInTheDocument();
  });

  it("goes to Google's own page for BigQuery, and back to the source from there", async () => {
    const { connect, startSignIn, navigate, check } = setup([], shipped("bigquery"));
    expect(screen.getByText(/BigQuery charges you for what DCS asks it/)).toBeInTheDocument();
    expect(screen.getByLabelText("Sign in with")).toHaveValue("oauth2");
    expect(screen.queryByTestId("snippet")).not.toBeInTheDocument();
    type("Project ID", "acme-analytics-314159");
    await press("Continue to Google");
    await waitFor(() => expect(navigate).toHaveBeenCalledWith("https://accounts.google.com/o/oauth2"));
    expect(connect).toHaveBeenCalledWith({
      channel: "database",
      connector: "bigquery",
      auth_type: "oauth2",
      name: "BigQuery",
      settings: { project: "acme-analytics-314159" },
    });
    expect(startSignIn).toHaveBeenCalledWith("d1", "google");
    expect(check).not.toHaveBeenCalled();
    expect(await screen.findByRole("button", { name: "Sign in with Google" })).toBeInTheDocument(); // if they come back by hand
  });

  it("takes a service account's key for BigQuery instead, with the commands that make it", async () => {
    const { connect } = setup([{ ok: true, reason: null }], shipped("bigquery"));
    fireEvent.change(screen.getByLabelText("Sign in with"), { target: { value: "api_key" } });
    type("Project ID", "acme-analytics-314159");
    expect(screen.getByLabelText("Lines that let DCS in")).toHaveTextContent(
      "--member=serviceAccount:dcs-reader@acme-analytics-314159.iam.gserviceaccount.com --role=roles/bigquery.dataViewer",
    );
    type("Service account key", '{"a": 1}');
    await press("Connect and test");
    expect(screen.getByText(/does not look like a service account key/)).toBeInTheDocument();
    const key = '{ "type": "service_account", "private_key": "x" }';
    type("Service account key", key);
    await press("Connect and test");
    expect(await screen.findByText("Signed in: DCS can read your warehouse.")).toBeInTheDocument();
    expect(connect).toHaveBeenCalledWith(expect.objectContaining({ auth_type: "api_key", credentials: { service_account_key: key } }));
    expect(document.body.innerHTML).not.toContain("private_key");
  });
});

describe("a database source's controls", () => {
  it("words a refused sign-in as a database's", async () => {
    const check = vi.fn(async () => ({ ok: true as const, check: { ok: false, reason: "unreachable" } }));
    render(<SyncControls sourceId="d1" channel="database" ready sync={vi.fn()} check={check} />);
    fireEvent.click(screen.getByRole("button", { name: "Test sign-in" }));
    expect(await screen.findByText("DCS could not reach the database")).toBeInTheDocument();
  });

  function settings(kept = new Kept(), extra: Partial<DatabaseConnectionProps> = {}) {
    const side = servers(kept);
    const props = { source: kept.source(), connector: POSTGRES, canWrite: true, ...side, ...extra } as DatabaseConnectionProps;
    render(<DatabaseConnection {...props} />);
    return side;
  }

  it("words a warehouse's refusal as a warehouse's", async () => {
    const check = vi.fn(async () => ({ ok: true as const, check: { ok: false, reason: "unauthorized" } }));
    render(<SyncControls sourceId="d1" channel="database" connector="snowflake" ready sync={vi.fn()} check={check} />);
    await press("Test sign-in");
    expect(await screen.findByText("The warehouse refused the sign-in")).toBeInTheDocument();
  });

  it("saves its settings and says what follows, and replaces its password", async () => {
    const { save } = settings();
    fireEvent.change(screen.getByLabelText(/^Database/), { target: { value: "shop_2027" } });
    fireEvent.click(screen.getByRole("button", { name: "Save settings" }));
    expect(await screen.findByText(/find its tables again/)).toBeInTheDocument();
    expect(save).toHaveBeenCalledWith("d1", { settings: { host: "db.example.com", port: 5432, database: "shop_2027" } });
    fireEvent.change(screen.getByLabelText("User"), { target: { value: "dcs_reader" } });
    fireEvent.change(screen.getByLabelText("Password"), { target: { value: "n3w" } });
    const button = screen.getByRole("button", { name: "Save credential" });
    await waitFor(() => expect(button).toBeEnabled());
    fireEvent.click(button);
    await waitFor(() => expect(save).toHaveBeenLastCalledWith("d1", { credentials: { user: "dcs_reader", password: "n3w" } }));
  });

  it("moves to another host only with the user and password typed again", async () => {
    const { save } = settings();
    expect(screen.getByText("Replace the credential")).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText(/^Host/), { target: { value: "new.example.com" } });
    expect(screen.getByText(/This is another host/)).toBeInTheDocument();
    expect(screen.queryByText("Replace the credential")).not.toBeInTheDocument(); // one place to type it
    const button = screen.getByRole("button", { name: "Save settings" });
    fireEvent.click(button);
    expect(await screen.findAllByText("Required.")).toHaveLength(2);
    expect(save).not.toHaveBeenCalled();
    fireEvent.change(screen.getByLabelText("User"), { target: { value: "dcs_reader" } });
    fireEvent.change(screen.getByLabelText("Password"), { target: { value: "n3w" } });
    fireEvent.click(button);
    await waitFor(() =>
      expect(save).toHaveBeenCalledWith("d1", {
        settings: { host: "new.example.com", port: 5432, database: "shop" },
        credentials: { user: "dcs_reader", password: "n3w" },
      }),
    );
    await waitFor(() => expect(screen.getByText("Replace the credential")).toBeInTheDocument()); // the host is saved
    expect(document.body.innerHTML).not.toContain("n3w");
  });

  const SSH = { host: "bastion.example.com", port: 22, user: "dcs", host_key: HOST_KEY };
  const behind = () => {
    const kept = new Kept({ settings: { host: "10.0.0.5", port: 5432, database: "shop" } });
    kept.made = 1;
    kept.database = { ...kept.database, ssh: { ...SSH, ...kept.line(kept.database.settings) } };
    return kept;
  };

  it("says that the SSH server's line is a new one when the database moves behind it", async () => {
    const { save } = settings(behind());
    expect(screen.getByLabelText("Line for authorized_keys")).toHaveTextContent('permitopen="10.0.0.5:5432"');
    type("Port", "6432");
    await press("Save settings");
    expect(await screen.findByText(/The line for your SSH server is a new one/)).toBeInTheDocument();
    expect(screen.getByLabelText("Line for authorized_keys")).toHaveTextContent('permitopen="10.0.0.5:6432"');
    expect(save).toHaveBeenCalledWith("d1", { settings: { host: "10.0.0.5", port: 6432, database: "shop" } }); // the server did not change
  });

  it("compares a server that shows another host key with the one confirmed", async () => {
    const other = { algorithm: "ssh-rsa", fingerprint: "SHA256:other", key: "ssh-rsa AAAAother" };
    const hostKey = vi
      .fn()
      .mockResolvedValueOnce({ ok: true, shown: { ok: true, reason: null, host_key: HOST_KEY } })
      .mockResolvedValueOnce({ ok: true, shown: { ok: true, reason: null, host_key: other } })
      .mockResolvedValueOnce({ ok: true, shown: { ok: false, reason: "ssh_unreachable", host_key: null } });
    settings(behind(), { hostKey });
    await press("Look at its host key again");
    expect(await screen.findByText("It shows the key you confirmed.")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "It is the same: confirm" })).not.toBeInTheDocument();
    await press("Look at its host key again");
    expect(await screen.findByText("This is not the key you confirmed before.")).toBeInTheDocument();
    expect(screen.getByText("SHA256:other")).toBeInTheDocument();
    await press("Look at its host key again");
    expect(await screen.findByText("DCS could not reach your SSH server")).toBeInTheDocument();
  });

  it("goes back to a direct connection only with the password typed again", async () => {
    const { save } = settings(behind());
    fireEvent.click(screen.getByLabelText("Directly"));
    expect(screen.getByText(/This is another host/)).toBeInTheDocument();
    type("Host", "db.example.com");
    type("User", "dcs_reader");
    type("Password", "n3w");
    await press("Save settings");
    await waitFor(() => expect(screen.queryByText("Your SSH server")).not.toBeInTheDocument());
    expect(save).toHaveBeenCalledWith("d1", {
      settings: { host: "db.example.com", port: 5432, database: "shop" },
      ssh: { mode: "direct", port: 22 },
      credentials: { user: "dcs_reader", password: "n3w" },
    });
  });

  it("says when a server's certificate cannot be trusted alone", async () => {
    const certificate = vi.fn(async () => ({
      ok: true as const,
      shown: { ok: true, reason: null, certificate: { ...CERTIFICATE, self_signed: false, issuer: "Shop CA" }, pem: PEM, can_pin: false },
    }));
    settings(new Kept(), { certificate });
    fireEvent.click(screen.getByLabelText("This one certificate"));
    await press("Look at the server's certificate");
    expect(await screen.findByText("Shop CA")).toBeInTheDocument();
    expect(screen.getByText(/DCS cannot trust this one alone/)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "It is the same: trust it" })).not.toBeInTheDocument();
  });

  it("offers a warehouse its own sign-in: Google's page, or DCS's key", async () => {
    const google = new Kept({ connector: "bigquery", auth_type: "oauth2", settings: { project: "acme-analytics-314159" } });
    const { unmount } = render(<DatabaseConnection source={google.source()} connector={shipped("bigquery")} canWrite {...servers(google)} />);
    expect(screen.getByRole("button", { name: "Sign in with Google" })).toBeInTheDocument();
    expect(screen.queryByText("The server's certificate")).not.toBeInTheDocument();
    expect(screen.queryByText("Replace the credential")).not.toBeInTheDocument();
    unmount();
    const key = new Kept({ connector: "snowflake", auth_type: "generated_key_pair", public_key: null, settings: { account: "A", database: "D", user: "U" } });
    settings(key, { connector: shipped("snowflake") });
    expect(screen.getByText(/DCS cannot say which key it holds/)).toBeInTheDocument();
    await press("Make a new key");
    await press("Make the new key");
    expect(await screen.findByLabelText("Lines that let DCS in")).toHaveTextContent("ALTER USER U SET RSA_PUBLIC_KEY = 'MIIBkey1';");
  });

  it("shows who may only read how it is reached, and changes nothing", () => {
    settings(behind(), { canWrite: false });
    expect(screen.getByLabelText(/^SSH server/)).toBeDisabled();
    expect(screen.getByText("SHA256:abcDEF123")).toBeInTheDocument();
    expect(screen.queryAllByRole("button").map((b) => b.textContent)).toEqual(["Copy the line"]);
  });
});
