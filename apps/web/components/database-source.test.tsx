import type { Connector, Source, SourceTable, SourceTables, TableChoice } from "@dcs/api-client";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import { ConnectionSettings, SyncControls } from "./sources/api-source-controls";
import { ConnectDatabase } from "./sources/connect-database";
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
    networks: ["direct"],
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

describe("ConnectDatabase", () => {
  function setup(answers: { ok: boolean; reason: string | null }[] = [{ ok: true, reason: null }]) {
    // As the API: a source answers with the settings it was last given.
    let kept: Record<string, unknown> = {};
    const keep = (body: { settings?: Record<string, unknown> }, chosen: TableChoice[] = []): Source => {
      kept = body.settings ?? kept;
      const made = source(chosen);
      return { ...made, database: made.database ? { ...made.database, settings: kept } : made.database };
    };
    const connect = vi.fn(async (body: { settings?: Record<string, unknown> }) => ({ ok: true as const, source: keep(body) }));
    const check = vi.fn(async () => ({ ok: true as const, check: answers.shift() ?? { ok: true, reason: null } }));
    const save = vi.fn(async (_id: string, patch: { settings?: Record<string, unknown>; tables?: TableChoice[] }) => ({
      ok: true as const,
      source: keep(patch, patch.tables),
    }));
    const look = vi.fn(async () => ({ ok: true as const, tables: held(), looking: false }));
    const sync = vi.fn(async () => ({ ok: true as const, runId: "r1" }));
    render(
      <ConnectDatabase connector={POSTGRES} connect={connect} check={check} save={save} look={look} found={vi.fn()} columns={vi.fn()} sync={sync} />,
    );
    return { connect, check, save, look, sync };
  }

  function type(label: string, value: string) {
    fireEvent.change(screen.getByLabelText(new RegExp(`^${label}`)), { target: { value } });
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
    expect(password).toMatch(/^[A-Za-z0-9]{32}$/);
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
    const none = vi.fn();
    render(<ConnectDatabase connector={{ ...POSTGRES, connector: "mysql", database }} connect={none} check={none} save={none} look={none} found={none} columns={none} sync={none} />);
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
    const none = vi.fn();
    render(<ConnectDatabase connector={connector} connect={none} check={none} save={none} look={none} found={none} columns={none} sync={none} />);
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
    expect(screen.getByText(/Leave both empty/)).toBeInTheDocument();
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
    render(
      <ConnectDatabase connector={POSTGRES} connect={connect} check={vi.fn()} save={vi.fn()} look={vi.fn()} found={vi.fn()} columns={vi.fn()} sync={vi.fn()} />,
    );
    type("Host", "db.example.com");
    type("Database", "shop");
    type("Password", "s3cret");
    fireEvent.click(screen.getByRole("button", { name: "Connect and test" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Another source already has this name.");
  });
});

describe("a database source's controls", () => {
  it("words a refused sign-in as a database's", async () => {
    const check = vi.fn(async () => ({ ok: true as const, check: { ok: false, reason: "unreachable" } }));
    render(<SyncControls sourceId="d1" channel="database" ready sync={vi.fn()} check={check} />);
    fireEvent.click(screen.getByRole("button", { name: "Test sign-in" }));
    expect(await screen.findByText("DCS could not reach the database")).toBeInTheDocument();
  });

  it("saves its settings and says what follows, and replaces its password", async () => {
    const save = vi.fn(async () => ({ ok: true as const, source: source() }));
    render(<ConnectionSettings source={source()} connector={POSTGRES} canWrite save={save} />);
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
    const save = vi.fn(async () => ({ ok: true as const, source: source() }));
    render(<ConnectionSettings source={source()} connector={POSTGRES} canWrite save={save} />);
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
});
