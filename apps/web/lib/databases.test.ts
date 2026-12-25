import { existsSync, readdirSync, readFileSync } from "node:fs";
import { resolve } from "node:path";

import type { Connector, SourceColumn, SourceTable } from "@dcs/api-client";
import { describe, expect, it } from "vitest";

import {
  appConnectors,
  choicesOf,
  cursorChoices,
  DATABASE_REASONS,
  databaseAuthOption,
  databaseAuths,
  databaseBody,
  databaseConnectors,
  databaseReason,
  defaultNamespace,
  elsewhere,
  engineLine,
  findTables,
  fingerprintText,
  firstPick,
  hasKey,
  hostKeyCommand,
  isWarehouse,
  missingTables,
  newPassword,
  picksOf,
  readsInOffice,
  readSsh,
  readTrust,
  rowsText,
  samePicks,
  snippetText,
  snippetValues,
  sshForm,
  takesSsh,
  trustText,
  unconfirmed,
  WAREHOUSE_REASONS,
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

interface Spec {
  connector: string;
  auth: Connector["auth"];
  database: { engine: string; networks: string[]; transport: string; snippet: { text: string } };
  config_schema: { properties: Record<string, { default?: unknown }> };
}

/** The spec of every database connector this release ships, as the API reads them. */
const SHIPPED: Spec[] = (() => {
  const root = resolve(__dirname, "../../../connectors");
  return readdirSync(root)
    .map((id) => resolve(root, id, "src", `dcs_connector_${id}`, "spec.json"))
    .filter(existsSync)
    .map((path) => JSON.parse(readFileSync(path, "utf8")) as Spec)
    .filter((spec) => Boolean(spec.database));
})();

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

  it("writes BigQuery's as shell commands, a project of a domain as Google writes its accounts", () => {
    const text = "gcloud x --project={{database}} --member=serviceAccount:dcs-reader@{{database}}.iam.gserviceaccount.com";
    expect(snippetText("bigquery", text, snippetValues({ project: "acme-analytics-314159" }))).toBe(
      "gcloud x --project=acme-analytics-314159 --member=serviceAccount:dcs-reader@acme-analytics-314159.iam.gserviceaccount.com",
    );
    expect(snippetText("bigquery", text, snippetValues({ project: "example.com:shop-1" }))).toBe(
      "gcloud x --project=example.com:shop-1 --member=serviceAccount:dcs-reader@shop-1.example.com.iam.gserviceaccount.com",
    );
    expect(snippetText("bigquery", text, snippetValues({}))).toContain("--project=PROJECT_ID "); // no < for a shell to read
    expect(snippetText("bigquery", text, snippetValues({ project: "x; rm -rf ~ 'y'" }))).toContain(
      "--project='x; rm -rf ~ '\\''y'\\''' --member=serviceAccount:dcs-reader@'x; rm -rf ~ '\\''y'\\'''.iam",
    );
  });

  it("writes Snowflake's names as DCS reads them: plain ones without quotes, any other exactly", () => {
    const text = "CREATE USER {{user}};\nGRANT USAGE ON DATABASE {{database}} TO ROLE {{user}};\nSET RSA_PUBLIC_KEY = '{{public_key}}';";
    const filled = (database: string) => snippetText("snowflake", text, snippetValues({ user: "DCS_READER", database }, { public_key: "MIIB+/=" }));
    expect(filled("analytics")).toBe(
      "CREATE USER DCS_READER;\nGRANT USAGE ON DATABASE analytics TO ROLE DCS_READER;\nSET RSA_PUBLIC_KEY = 'MIIB+/=';",
    );
    expect(filled("Sales 2026")).toContain('ON DATABASE "Sales 2026" TO');
    expect(filled('"Sales"')).toContain('ON DATABASE "Sales" TO'); // typed in quotes: that exact name
    expect(filled('"a" TO ROLE x; DROP DATABASE y; --"')).toContain('ON DATABASE "a"" TO ROLE x; DROP DATABASE y; --" TO');
  });

  it("names an Oracle schema as the server keeps it, and its password as a name is written", () => {
    const text = "CREATE USER {{user}} IDENTIFIED BY {{password}};\nWHERE owner = '{{schema}}'";
    const filled = (values: Record<string, string>) => snippetText("oracle", text, { user: "dcs_reader", ...values });
    expect(filled({})).toBe("CREATE USER dcs_reader IDENTIFIED BY <password>;\nWHERE owner = '<schema>'");
    expect(filled({ password: "9lives", schema: "shop" })).toBe('CREATE USER dcs_reader IDENTIFIED BY "9lives";\nWHERE owner = \'SHOP\'');
    expect(filled({ schema: '"Shop"' })).toContain("owner = 'Shop'"); // typed in quotes: that exact name
    expect(filled({ schema: "the shop's" })).toContain("owner = 'the shop''s'");
    // what no name or password of Oracle's can be still never ends its quotes
    const hostile = filled({ user: 'a"; DROP USER shop; --', password: 'x"; DROP USER shop; --' });
    expect(hostile).toContain('CREATE USER "a""; DROP USER shop; --" IDENTIFIED BY "x""; DROP USER shop; --";');
  });

  it("writes SQL Server's names in brackets, and its password as a text in Unicode", () => {
    const text = "CREATE LOGIN {{user}} WITH PASSWORD = {{password}};\nUSE {{database}};";
    const filled = (values: Record<string, string>) => snippetText("mssql", text, { user: "dcs_reader", ...values });
    expect(filled({})).toBe("CREATE LOGIN [dcs_reader] WITH PASSWORD = <password>;\nUSE <database>;");
    expect(filled({ password: "it's ₹9", database: "Shop DB" })).toBe(
      "CREATE LOGIN [dcs_reader] WITH PASSWORD = N'it''s ₹9';\nUSE [Shop DB];",
    );
    const hostile = filled({ password: "x'; DROP DATABASE shop; --", database: "a]; DROP DATABASE shop; --" });
    expect(hostile).toContain("PASSWORD = N'x''; DROP DATABASE shop; --';\nUSE [a]]; DROP DATABASE shop; --];");
  });

  it("knows how to quote for every engine this release connects, and fills every marker in", () => {
    const engines = ["bigquery", "mariadb", "mongodb", "mssql", "mysql", "oracle", "postgres", "snowflake"];
    expect(SHIPPED.map((s) => s.connector)).toEqual(expect.arrayContaining(engines));
    for (const spec of SHIPPED) {
      const settings = Object.fromEntries(Object.keys(spec.config_schema.properties).map((k) => [k, "acme-shop"]));
      const more = { user: "dcs_reader", password: "s3cret", namespace: "public", public_key: "MIIB" };
      const { engine, snippet } = spec.database;
      const filled = snippetText(engine, snippet.text, snippetValues(settings, more));
      expect(filled, engine).not.toMatch(/\{\{|<\w+>|PROJECT_ID/);
      expect(filled, engine).toContain("acme-shop");
      if (snippet.text.includes("{{password}}")) expect(filled, engine).toMatch(/["']s3cret["']/);
    }
  });

  it("leaves an engine it cannot quote for as the spec has it", () => {
    expect(snippetText("sybase", SNIPPET, { user: "dcs" })).toBe(SNIPPET);
    expect(snippetText("postgres", "{{constructor}}", {})).toBe("<constructor>");
    expect([defaultNamespace("postgres"), defaultNamespace("sybase")]).toEqual(["public", ""]);
  });

  it("makes a password no engine needs escaped, a new one each time", () => {
    const one = newPassword();
    expect(one).toMatch(/^[A-Za-z0-9]{30}$/); // the most an Oracle before 23ai takes
    expect(newPassword()).not.toBe(one);
    // bytes above the fair range are thrown away, not folded onto the first letters
    let calls = 0;
    const given = [[255, 255, 255, 255], [1, 1, 1, 1], [1, 25, 50, 1]]; // none of them fair; one kind of letter; some of each
    const made = newPassword(4, (b) => (b.set(given[calls++] ?? []), b));
    expect(calls).toBe(3);
    expect(made).toMatch(/^B[a-z]\dB$/);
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

describe("how DCS signs in", () => {
  const auths = (id: string) => databaseAuths(SHIPPED.find((s) => s.connector === id) ?? { auth: [] });

  it("offers each engine's own ways, and names them for their owner", () => {
    expect(auths("postgres").map(databaseAuthOption)).toEqual(["Username and password"]);
    expect(auths("bigquery").map(databaseAuthOption)).toEqual(["Sign in with Google", "Service account key (JSON)"]);
    expect(auths("snowflake").map(databaseAuthOption)).toEqual(["A key DCS made"]);
    expect(databaseAuths({ auth: [{ type: "oauth2" }, { type: "api_key", fields: [] }] })).toEqual([]);
  });

  it("sends nothing for a sign-in at the vendor's page or a key DCS makes", () => {
    for (const [id, type] of [["bigquery", "oauth2"], ["snowflake", "generated_key_pair"]] as const) {
      const auth = auths(id).find((a) => a.type === type);
      const built = databaseBody({ connector: { connector: id, auth: auths(id) }, auth, name: "W", values: { password: "x" }, settings: { a: 1 } });
      expect(built).toEqual({ body: { channel: "database", connector: id, auth_type: type, name: "W", settings: { a: 1 } } });
    }
  });

  it("tells the warehouses from the databases, and which take an SSH server", () => {
    for (const spec of SHIPPED) {
      expect(isWarehouse(spec.connector), spec.connector).toBe(spec.database.transport === "https");
    }
    const line = (id: string) => engineLine(SHIPPED.find((s) => s.connector === id) as unknown as Connector);
    expect([line("postgres"), line("snowflake")]).toEqual([
      "Over TLS or through your SSH server, with a read-only user",
      "At its vendor's own address, reading only",
    ]);
    expect(takesSsh({ database: undefined })).toBe(false);
  });
});

describe("the way there", () => {
  const direct = { mode: "direct" as const, port: 22 };
  const tunnel = { mode: "tunnel" as const, host: "bastion.example.com", port: 22, user: "dcs" };

  it("reads the SSH server's fields as the API does", () => {
    expect(readSsh(sshForm())).toEqual({ ssh: direct });
    expect(readSsh({ mode: "tunnel", host: " bastion.example.com ", port: "", user: "dcs" })).toEqual({ ssh: tunnel });
    expect(readSsh({ mode: "tunnel", host: "ssh://dcs@bastion", port: "70000", user: "a b" })).toEqual({
      errors: {
        host: "The server's name or address alone, without ssh:// or a user.",
        user: "This does not look like a user's name.",
        port: "A port from 1 to 65535.",
      },
    });
    expect(readSsh({ mode: "tunnel", host: "", port: "22", user: "" })).toEqual({ errors: { host: "Required.", user: "Required." } });
    const now = { host: "bastion.example.com", port: 2222, user: "dcs", host_key: null, public_key: null, authorized_key: null };
    expect(sshForm(now)).toEqual({ mode: "tunnel", host: "bastion.example.com", port: "2222", user: "dcs" });
  });

  it("asks for the credential again when it would go to another host", () => {
    const connector = { hosts: ["host"] };
    const settings = { host: "db.example.com", port: 5432 };
    const from = (ssh?: typeof tunnel) => (now: Parameters<typeof elsewhere>[2]) => elsewhere(connector, { settings, ssh }, now);
    expect(from()({ settings: { ...settings, port: 6432 }, ssh: direct })).toBe(false);
    expect(from()({ settings: { ...settings, host: "db2.example.com" }, ssh: direct })).toBe(true);
    expect(from()({ settings, ssh: tunnel })).toBe(true); // the name now means what the SSH server says
    expect(from(tunnel)({ settings, ssh: direct })).toBe(true);
    expect(from(tunnel)({ settings, ssh: { ...tunnel, host: "Bastion.example.com.", port: 2222 } })).toBe(false); // the same server
    expect(from(tunnel)({ settings, ssh: { ...tunnel, host: "other.example.com" } })).toBe(true);
  });

  it("says when a host key waits for its owner, and what prints the same fingerprint", () => {
    const key = { algorithm: "ssh-ed25519", fingerprint: "SHA256:x", key: "ssh-ed25519 AAAA" };
    const ssh = { host: "b", port: 22, user: "dcs", public_key: null, authorized_key: null };
    expect([unconfirmed(null), unconfirmed({ ssh: null }), unconfirmed({ ssh: { ...ssh, host_key: null } }), unconfirmed({ ssh: { ...ssh, host_key: key } })]).toEqual([
      false,
      false,
      true,
      false,
    ]);
    expect(["ssh-ed25519", "ecdsa-sha2-nistp256", "ssh-rsa"].map(hostKeyCommand)).toEqual([
      "ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub",
      "ssh-keygen -lf /etc/ssh/ssh_host_ecdsa_key.pub",
      "ssh-keygen -lf /etc/ssh/ssh_host_rsa_key.pub",
    ]);
  });
});

describe("what a server is trusted by", () => {
  const PEM = "-----BEGIN CERTIFICATE-----\nMIIB\n-----END CERTIFICATE-----";

  it("takes a certificate, and never a private key", () => {
    expect(readTrust({ mode: "public", certificate: "left over", checkName: false })).toEqual({ tls: { mode: "public", check_name: true } });
    expect(readTrust({ mode: "ca", certificate: ` ${PEM}\n`, checkName: false })).toEqual({ tls: { mode: "ca", certificate: PEM, check_name: false } });
    const refused = (certificate: string) => {
      const read = readTrust({ mode: "ca", certificate, checkName: true });
      return "error" in read ? read.error : "";
    };
    expect(refused("")).toMatch(/^Paste/);
    expect(refused("MIIB")).toMatch(/not a certificate in PEM form/);
    expect(refused(`${PEM}\n-----BEGIN RSA PRIVATE KEY-----`)).toMatch(/private key. Nothing was sent/);
    expect(refused(PEM + "x".repeat(70_000))).toMatch(/larger than 64 KiB/);
  });

  it("says it in words", () => {
    const words = (mode: "public" | "ca" | "pinned", check_name = true, tunnelled = false) => trustText({ mode, check_name }, tunnelled);
    expect([words("public"), words("public", true, true)]).toEqual(["A public authority", "The SSH connection, and TLS where the database offers it"]);
    expect([words("ca"), words("ca", false), words("pinned")]).toEqual([
      "Your own authority's certificate",
      "Your own authority's certificate, whatever name the server's has",
      "One certificate, the server's own",
    ]);
    expect(fingerprintText("0a1bff")).toBe("0A:1B:FF");
  });
});

describe("a database in an office", () => {
  it("is offered to DCS Bridge for the engines this release reads there, and no others", () => {
    const catalog = readFileSync(resolve(process.cwd(), "../../services/control_api/src/control_api/catalog.py"), "utf8");
    const engines: string[] = /^BRIDGE_ENGINES\b[^{]*\{([^}]*)\}/m.exec(catalog)?.[1]?.match(/[a-z]+/g) ?? [];
    expect(engines).toContain("postgres");
    for (const spec of SHIPPED) expect(readsInOffice(spec.connector), spec.connector).toBe(engines.includes(spec.connector));
  });
});

describe("databaseReason", () => {
  it("words every reason a database gives, and falls back with the code", () => {
    const codes = ["unauthorized", "forbidden", "not_found", "rate_limited", "unreachable", "redirected", "vendor_error", "invalid_settings"];
    codes.push("ssh_host_key_unconfirmed", "ssh_host_key_changed", "ssh_unreachable", "ssh_refused", "ssh_forward_refused", "ssh_database_unreachable");
    for (const code of [...codes, "blocked_address", "tls_failed", "timed_out", "table_too_large", "key_not_unique", "no_tables"]) {
      expect(databaseReason(code), code).toBe(DATABASE_REASONS[code]);
      expect(databaseReason(code)?.help).not.toMatch(/\bapp\b/);
    }
    expect(databaseReason("odd")).toEqual({ title: "Stopped", help: "The sync stopped (odd)." });
    expect(databaseReason("toString")?.title).toBe("Stopped");
    expect(databaseReason(null)).toBeUndefined();
  });

  it("words a warehouse's as a warehouse's: no host, port or password", () => {
    for (const code of Object.keys(WAREHOUSE_REASONS)) {
      const { title, help } = databaseReason(code, "snowflake") ?? { title: "", help: "" };
      expect(databaseReason(code, "postgres"), code).toBe(DATABASE_REASONS[code]);
      expect(`${title} ${help}`, code).not.toMatch(/\b(host|port|password|firewall|database server)\b/);
    }
    expect(databaseReason("cost_limit", "bigquery")).toBe(DATABASE_REASONS.cost_limit); // a warehouse's already
    expect(databaseReason("toString", "bigquery")?.title).toBe("Stopped");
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
