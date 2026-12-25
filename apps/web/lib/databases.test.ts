import type { Connector, SourceColumn, SourceTable } from "@dcs/api-client";
import { describe, expect, it } from "vitest";

import {
  appConnectors,
  choicesOf,
  cursorChoices,
  DATABASE_REASONS,
  databaseBody,
  databaseConnectors,
  databaseReason,
  defaultNamespace,
  findTables,
  firstPick,
  hasKey,
  missingTables,
  newPassword,
  picksOf,
  rowsText,
  samePicks,
  snippetText,
  withKey,
} from "./databases";

const SNIPPET =
  "CREATE ROLE {{user}} LOGIN PASSWORD '{{password}}';\nGRANT CONNECT ON DATABASE {{database}} TO {{user}};\nGRANT USAGE ON SCHEMA {{namespace}} TO {{user}};";

const POSTGRES: Pick<Connector, "connector" | "auth"> = {
  connector: "postgres",
  auth: [
    {
      type: "basic",
      fields: [
        { name: "user", title: "User", secret: false, pattern: "^[A-Za-z_][A-Za-z0-9_$]{0,62}$", max_length: 63 },
        { name: "password", title: "Password", secret: true, max_length: 1024 },
      ],
    },
  ],
};

function table(extra: Partial<SourceTable> = {}): SourceTable {
  return {
    stream: "orders",
    title: "public.orders",
    namespace: "public",
    kind: "table",
    key: ["id"],
    cursors: ["updated_at", "modified_on"],
    estimated_rows: 120000,
    column_count: 9,
    choice: null,
    ...extra,
  };
}

const COLUMNS: SourceColumn[] = [
  { name: "day", type: "DATE", nullable: false, cursor: true },
  { name: "shop", type: "TEXT", nullable: false, cursor: false },
  { name: "till", type: "INTEGER", nullable: false, cursor: true },
];

describe("connectors", () => {
  it("parts the databases from the apps", () => {
    const all = [{ connector: "razorpay" }, { connector: "postgres", database: { engine: "postgres" } }] as Connector[];
    expect(databaseConnectors(all).map((c) => c.connector)).toEqual(["postgres"]);
    expect(appConnectors(all).map((c) => c.connector)).toEqual(["razorpay"]);
  });
});

describe("the read-only user's snippet", () => {
  it("fills in what is typed, quoted as the engine writes it, and marks the rest", () => {
    expect(snippetText("postgres", SNIPPET, { user: "dcs_reader", namespace: "public", password: "" })).toBe(
      `CREATE ROLE "dcs_reader" LOGIN PASSWORD '<password>';\nGRANT CONNECT ON DATABASE <database> TO "dcs_reader";\nGRANT USAGE ON SCHEMA "public" TO "dcs_reader";`,
    );
  });

  it("keeps a hostile value a value", () => {
    const text = snippetText("postgres", SNIPPET, {
      user: 'a"; DROP TABLE orders; --',
      password: "x'; DROP TABLE orders; --{{user}}",
      database: "shop $& {{password}}",
      namespace: "public",
    });
    expect(text).toContain(`CREATE ROLE "a""; DROP TABLE orders; --" LOGIN PASSWORD 'x''; DROP TABLE orders; --{{user}}';`);
    expect(text).toContain('ON DATABASE "shop $& {{password}}" TO'); // filled in once, never read again
  });

  it.each(["mysql", "mariadb"])("quotes as %s does, where a backslash escapes too", (engine) => {
    const text = "CREATE USER {{user}}@'%' IDENTIFIED BY '{{password}}';\nGRANT SELECT ON {{database}}.* TO {{user}}@'%';";
    expect(snippetText(engine, text, { user: "dcs_reader", password: "", database: "shop" })).toBe(
      "CREATE USER `dcs_reader`@'%' IDENTIFIED BY '<password>';\nGRANT SELECT ON `shop`.* TO `dcs_reader`@'%';",
    );
    const hostile = snippetText(engine, text, { user: "a`@'%'; DROP DATABASE shop; --", password: "x\\'; DROP DATABASE shop; --", database: "s" });
    expect(hostile).toContain("CREATE USER `a``@'%'; DROP DATABASE shop; --`@'%'");
    expect(hostile).toContain("IDENTIFIED BY 'x\\\\''; DROP DATABASE shop; --';"); // \\ is one backslash, '' one quote
    expect(defaultNamespace(engine)).toBe(""); // one database, one source
  });

  it("writes MongoDB's as JavaScript", () => {
    const text = "createUser({ user: '{{user}}', pwd: '{{password}}', roles: [{ role: 'read', db: '{{database}}' }] })";
    expect(snippetText("mongodb", text, { user: "dcs_reader", password: "", database: "shop" })).toBe(
      `createUser({ user: "dcs_reader", pwd: '<password>', roles: [{ role: 'read', db: "shop" }] })`,
    );
    const password = `x"' }); db.dropDatabase(); //\\`;
    const hostile = snippetText("mongodb", text, { user: "a", password, database: "s" });
    const made: unknown[] = [];
    new Function("createUser", hostile)((user: unknown) => made.push(user)); // as the shell would run it
    expect(made).toEqual([{ user: "a", pwd: password, roles: [{ role: "read", db: "s" }] }]);
  });

  it("leaves an engine it cannot quote for as the spec has it", () => {
    expect(snippetText("sybase", SNIPPET, { user: "dcs" })).toBe(SNIPPET);
    expect(snippetText("postgres", "{{constructor}}", {})).toBe("<constructor>");
    expect([defaultNamespace("postgres"), defaultNamespace("sybase")]).toEqual(["public", ""]);
  });

  it("makes a password no engine needs escaped, a new one each time", () => {
    const one = newPassword();
    expect(one).toMatch(/^[A-Za-z0-9]{32}$/);
    expect(newPassword()).not.toBe(one);
    // bytes above the fair range are thrown away, not folded onto the first letters
    let calls = 0;
    const made = newPassword(4, (b) => b.fill(calls++ === 0 ? 255 : 1));
    expect([made, calls]).toEqual(["BBBB", 2]);
  });
});

describe("databaseBody", () => {
  const input = { connector: POSTGRES, name: " Shop ", values: { user: "dcs_reader", password: " s3cret " }, settings: { host: "db.example.com" } };

  it("builds what POST /v1/sources takes", () => {
    expect(databaseBody(input)).toEqual({
      body: {
        channel: "database",
        connector: "postgres",
        auth_type: "basic",
        name: "Shop",
        settings: { host: "db.example.com" },
        credentials: { user: "dcs_reader", password: "s3cret" },
      },
    });
  });

  it("says what is missing, never echoing a value", () => {
    const found = databaseBody({ ...input, name: "", values: { user: "9lives" } });
    expect(found).toEqual({
      errors: {
        name: "Give the source a name.",
        "credentials.user": "This does not look like a user.",
        "credentials.password": "Required.",
      },
    });
    expect(databaseBody({ ...input, name: "x".repeat(121) })).toEqual({ errors: { name: "Use at most 120 characters." } });
  });
});

describe("databaseReason", () => {
  it("words every reason a database gives, and falls back with the code", () => {
    const codes = ["unauthorized", "forbidden", "not_found", "rate_limited", "unreachable", "vendor_error", "invalid_settings"];
    codes.push("ssh_host_key_unconfirmed", "ssh_host_key_changed", "ssh_unreachable", "ssh_refused", "ssh_forward_refused", "ssh_database_unreachable");
    for (const code of [...codes, "blocked_address", "tls_failed", "timed_out", "table_too_large", "key_not_unique"]) {
      expect(databaseReason(code), code).toBe(DATABASE_REASONS[code]);
      expect(databaseReason(code)?.help).not.toMatch(/\bapp\b/);
    }
    expect(databaseReason("odd")).toEqual({ title: "Stopped", help: "The sync stopped (odd)." });
    expect(databaseReason("toString")?.title).toBe("Stopped");
    expect(databaseReason(null)).toBeUndefined();
  });
});

describe("the tables chosen", () => {
  it("reads a new choice by its likeliest column when it has a key, else whole", () => {
    expect(firstPick(table())).toEqual({ cursor: "updated_at", key: [] });
    expect(firstPick(table({ key: [] }))).toEqual({ cursor: null, key: [] });
    expect(firstPick(table({ cursors: [] }))).toEqual({ cursor: null, key: [] });
  });

  it("offers DCS's proposals first, then every column that can order changes, and keeps the one chosen", () => {
    expect(cursorChoices(table(), undefined, null)).toEqual(["updated_at", "modified_on"]);
    expect(cursorChoices(table(), COLUMNS, "gone_since")).toEqual(["updated_at", "modified_on", "day", "till", "gone_since"]);
  });

  it("keeps a named key in the table's order, and drops the cursor with the last of it", () => {
    const pick = withKey({ cursor: null, key: [] }, ["till", "day"], COLUMNS);
    expect(pick).toEqual({ cursor: null, key: ["day", "till"] });
    expect(withKey({ cursor: "day", key: ["day"] }, [], COLUMNS)).toEqual({ cursor: null, key: [] });
    expect([hasKey(table()), hasKey(table({ key: [] })), hasKey(table({ key: [] }), pick)]).toEqual([true, false, true]);
  });

  it("goes to the API and back in one order", () => {
    const chosen = [
      { stream: "b", cursor: null, key: [] },
      { stream: "a", cursor: "at", key: ["id"] },
    ];
    const picks = picksOf(chosen);
    expect(choicesOf(picks).map((c) => c.stream)).toEqual(["a", "b"]);
    expect(samePicks(picks, picksOf([...chosen].reverse()))).toBe(true);
    expect(samePicks(picks, { ...picks, b: { cursor: "at", key: [] } })).toBe(false);
    expect(missingTables(picks, [{ stream: "a" }])).toEqual(["b"]);
  });

  it("finds tables by every word, and says about how large they are", () => {
    const tables = [table(), table({ stream: "sales_orders_1f2e3d4c", title: "sales.Orders 2026" })];
    expect(findTables(tables, "")).toHaveLength(2);
    expect(findTables(tables, "ORDERS sales").map((t) => t.stream)).toEqual(["sales_orders_1f2e3d4c"]);
    expect([rowsText(null), rowsText(1), rowsText(120000)]).toEqual(["size not known", "about 1 row", "about 1,20,000 rows"]);
  });
});
