import type { Connector, ConnectorAuth } from "@dcs/api-client";
import { describe, expect, it } from "vitest";

import {
  authLabel,
  authOption,
  callbackQuery,
  checkReason,
  connectBody,
  connectorLabel,
  credentialErrors,
  credentialValues,
  defaultStreams,
  hostChanged,
  keyAuths,
  needsSignIn,
  oauthAuth,
  providerLabel,
  readMode,
  readSettings,
  settingsForm,
  SIGNIN_OUTCOMES,
  signInAuths,
  signinNotice,
  signinTarget,
} from "./connectors";

// The shape of connectors/razorpay's spec.json (a key pair) with an OAuth auth beside it.
const KEYS: ConnectorAuth = {
  type: "api_key_pair",
  fields: [
    { name: "key_id", title: "Key ID", secret: false, pattern: "^rzp_(live|test)_[A-Za-z0-9]{6,40}$", max_length: 64 },
    { name: "key_secret", title: "Key secret", secret: true, max_length: 128 },
  ],
  help: "In the Razorpay Dashboard: Account & Settings, then API Keys.",
};
const CONNECTOR: Connector = {
  connector: "razorpay",
  version: "1.0.0",
  auth: [KEYS, { type: "oauth2", provider: "razorpay" }],
  hosts: [],
  config_schema: {
    type: "object",
    properties: { start_date: { type: "string", title: "Read data from", format: "date" } },
    required: [],
    additionalProperties: false,
  },
  streams: [
    { name: "payments", title: "Payments", primary_key: ["id"], cursor_field: "created_at", default: true },
    { name: "settlements", title: "Settlements", primary_key: ["id"], cursor_field: null, default: false },
  ],
};
const GOOD = { key_id: "rzp_test_ABC123def", key_secret: "s3cret" };

describe("hostChanged", () => {
  const shop = { host: "db.shop.example", port: 5432 };
  it("sees another host, and nothing else", () => {
    const at = (now: Record<string, unknown>) => hostChanged({ hosts: ["host"] }, shop, { ...shop, ...now });
    expect(at({ port: 6432 })).toBe(false);
    expect(at({ host: " DB.shop.example. " })).toBe(false);
    expect(at({ host: "db.shop.example.org" })).toBe(true);
    expect(at({ host: undefined })).toBe(true);
    expect(hostChanged({ hosts: [] }, shop, { host: "elsewhere" })).toBe(false);
  });
});

describe("the connector's form", () => {
  it("offers its key auths only, in words", () => {
    expect(keyAuths(CONNECTOR).map((a) => a.type)).toEqual(["api_key_pair"]);
    expect(keyAuths({ auth: [{ type: "oauth2" }] })).toEqual([]);
    expect([authLabel("api_key_pair"), authLabel("basic"), authLabel("custom_thing")]).toEqual([
      "Key ID and secret",
      "Username and password",
      "custom thing",
    ]);
    expect(connectorLabel("google_sheets")).toBe("Google sheets");
    const databases = ["postgres", "mysql", "mariadb", "mongodb", "mssql"].map(connectorLabel);
    expect(databases).toEqual(["PostgreSQL", "MySQL", "MariaDB", "MongoDB", "SQL Server"]);
    expect(connectorLabel("constructor")).toBe("Constructor"); // a name the prototype brings is no connector's
  });

  it("checks credentials as the API does, never echoing a value", () => {
    const fields = KEYS.fields ?? [];
    expect(credentialErrors(fields, GOOD)).toEqual({});
    const errors = credentialErrors(fields, { key_id: "not-a-key", key_secret: "" });
    expect(errors).toEqual({ key_id: "This does not look like a key id.", key_secret: "Required." });
    expect(JSON.stringify(errors)).not.toContain("not-a-key");
    expect(credentialErrors(fields, { ...GOOD, key_secret: "x".repeat(129) }).key_secret).toBe("At most 128 characters.");
    // a pattern this browser cannot compile is left to the API
    expect(credentialErrors([{ name: "k", title: "Key", secret: true, pattern: "(?P<x>a)" }], { k: "b" })).toEqual({});
    // only the auth's own fields, trimmed
    expect(credentialValues(fields, { key_id: " rzp_test_ABC123def\n", key_secret: "s3cret", extra: "x" })).toEqual(GOOD);
  });

  it("starts with the spec's default streams and says how each is read", () => {
    expect(defaultStreams(CONNECTOR.streams)).toEqual(["payments"]);
    expect(readMode({ cursor_field: "created_at" })).toMatch(/New and changed/);
    expect(readMode({ cursor_field: null })).toMatch(/Everything/);
  });

  it("draws the settings from the config schema, starting from the source's own", () => {
    const fresh = settingsForm(CONNECTOR.config_schema);
    expect(fresh.simple).toBe(true);
    expect(fresh.fields.map((f) => [f.name, f.kind, f.label])).toEqual([["start_date", "date", "Read data from"]]);
    expect(fresh.values).toEqual({ start_date: "" });
    expect(settingsForm(CONNECTOR.config_schema, { start_date: "2026-01-01" }).values).toEqual({ start_date: "2026-01-01" });
    expect(readSettings(fresh, { start_date: "" }, "")).toEqual({ settings: {} });
    expect(readSettings(fresh, { start_date: "2026-01-01" }, "")).toEqual({ settings: { start_date: "2026-01-01" } });
    // a schema the form cannot draw is edited as JSON
    const nested = settingsForm({ type: "object", properties: { region: { type: "object" } } }, { region: { id: 1 } });
    expect(nested.simple).toBe(false);
    expect(readSettings(nested, {}, '{"region": {"id": 2}}')).toEqual({ settings: { region: { id: 2 } } });
    expect(readSettings(nested, {}, "[1]")).toEqual({ errors: { json: "The settings must be a JSON object." } });
  });
});

describe("connectBody", () => {
  const input = { connector: "razorpay", name: " Razorpay ", auth: KEYS, values: GOOD, settings: {}, streams: ["settlements", "payments"] };

  it("builds what POST /v1/sources takes", () => {
    expect(connectBody(input)).toEqual({
      body: {
        channel: "api",
        connector: "razorpay",
        auth_type: "api_key_pair",
        credentials: GOOD,
        name: "Razorpay",
        settings: {},
        streams: ["payments", "settlements"],
      },
    });
  });

  it("says what is missing", () => {
    expect(connectBody({ ...input, name: " ", values: {}, streams: [] })).toEqual({
      errors: {
        name: "Give the source a name.",
        streams: "Choose at least one kind of data to read.",
        "credentials.key_id": "Required.",
        "credentials.key_secret": "Required.",
      },
    });
    expect(connectBody({ ...input, name: "x".repeat(121) })).toEqual({ errors: { name: "Use at most 120 characters." } });
  });
});

describe("checkReason", () => {
  it("words every reason a connector gives, and falls back with the code", () => {
    for (const code of ["unauthorized", "forbidden", "not_found", "rate_limited", "unreachable", "vendor_error", "invalid_settings", "blocked_address", "file_too_large"]) {
      expect(checkReason(code)?.title).not.toBe("Stopped");
    }
    expect(checkReason("new_code")).toEqual({ title: "Stopped", help: "The sync stopped (new_code)." });
    expect(checkReason(undefined)).toBeUndefined();
  });
});

// ---------------------------------------------------------------- OAuth sign-in (P4-T5b2, ADR-0122)

const SOURCE = "6f1c2b8e-4d3a-4f5b-9c7d-0e1f2a3b4c5d";

describe("OAuth sign-in", () => {
  it("offers the provider's page beside the key auths, named by the provider", () => {
    const hubspot = { auth: [{ type: "oauth2", provider: "hubspot" }] };
    expect(oauthAuth(CONNECTOR)?.provider).toBe("razorpay");
    expect(oauthAuth({ auth: [{ type: "oauth2" }] })).toBeUndefined(); // no provider: nothing to sign in at
    expect(signInAuths(CONNECTOR).map((a) => a.type)).toEqual(["api_key_pair", "oauth2"]);
    expect(signInAuths(hubspot).map(authOption)).toEqual(["Sign in with HubSpot"]);
    expect([providerLabel("hubspot"), providerLabel("zoho_crm"), providerLabel(null)]).toEqual(["HubSpot", "Zoho crm", "the app"]);
    expect(authOption(KEYS)).toBe("Key ID and secret");
  });

  it("creates an OAuth source without a credential", () => {
    const built = connectBody({
      connector: "razorpay",
      name: "Razorpay",
      auth: { type: "oauth2", provider: "razorpay" },
      values: { key_id: "typed-before-switching" },
      settings: {},
      streams: ["payments"],
    });
    expect(built).toEqual({
      body: { channel: "api", connector: "razorpay", auth_type: "oauth2", name: "Razorpay", settings: {}, streams: ["payments"] },
    });
    expect(JSON.stringify(built)).not.toContain("typed-before-switching");
  });

  it("passes only the state, the code and OAuth's error on to control-api", () => {
    const q = callbackQuery(new URLSearchParams({ state: "v1.abc.def", code: "c0de", scope: "x", next: "https://evil.test" }));
    expect(q?.toString()).toBe("state=v1.abc.def&code=c0de");
    expect(callbackQuery(new URLSearchParams({ state: "s", error: "access_denied" }))?.toString()).toBe("state=s&error=access_denied");
    expect(callbackQuery(new URLSearchParams({ code: "c0de" }))).toBeUndefined();
    expect(callbackQuery(new URLSearchParams({ state: "s".repeat(1025) }))).toBeUndefined();
  });

  it("passes a regional provider's server on as server, for control-api to check", () => {
    const q = callbackQuery(
      new URLSearchParams({ state: "s", code: "c", location: "eu", "accounts-server": "https://accounts.zoho.eu" }),
    );
    expect(q?.toString()).toBe("state=s&code=c&server=https%3A%2F%2Faccounts.zoho.eu");
    expect(callbackQuery(new URLSearchParams({ state: "s", "accounts-server": "x".repeat(300) }))?.get("server")).toHaveLength(200);
  });

  it("passes the shop Shopify names on as server, for control-api to check against the source's", () => {
    const q = callbackQuery(
      new URLSearchParams({ state: "s", code: "c", shop: "kesari-naturals.myshopify.com", hmac: "ab12", timestamp: "1" }),
    );
    expect(q?.toString()).toBe("state=s&code=c&server=kesari-naturals.myshopify.com");
  });

  it("passes Amazon's code and seller on, within their lengths (ADR-0137)", () => {
    const q = callbackQuery(new URLSearchParams({ state: "s", spapi_oauth_code: "c", selling_partner_id: "A3SELLER" }));
    expect(q?.toString()).toBe("state=s&code=c&selling_partner_id=A3SELLER");
    expect(callbackQuery(new URLSearchParams({ state: "s", selling_partner_id: "9".repeat(100) }))?.get("selling_partner_id")).toHaveLength(64);
  });

  it("passes the company QuickBooks names on, within its length", () => {
    const q = callbackQuery(new URLSearchParams({ state: "s", code: "c", realmId: "4620816365175201" }));
    expect(q?.toString()).toBe("state=s&code=c&realmId=4620816365175201");
    expect(callbackQuery(new URLSearchParams({ state: "s", realmId: "9".repeat(100) }))?.get("realmId")).toHaveLength(64);
  });

  it("returns to the source with fixed words, never the app's or the code", () => {
    expect(signinTarget({ ok: true, sourceId: SOURCE })).toBe(`/sources/${SOURCE}?signin=ok`);
    expect(signinTarget({ ok: false, slug: "oauth-denied", sourceId: SOURCE, reason: "access_denied" })).toBe(
      `/sources/${SOURCE}?signin=denied`,
    );
    expect(signinTarget({ ok: false, slug: "oauth-not-completed", sourceId: SOURCE, reason: "unreachable" })).toBe(
      `/sources/${SOURCE}?signin=not_completed&reason=unreachable`,
    );
    // no source named, a source that is not an ID, a slug or reason this app does not know
    expect(signinTarget({ ok: false, slug: "oauth-state-invalid" })).toBe("/sources?signin=invalid");
    expect(signinTarget({ ok: false, slug: "oauth-state-used", sourceId: "../../admin" })).toBe("/sources?signin=used");
    expect(signinTarget({ ok: false, slug: "something-else", sourceId: SOURCE, reason: "<b>x</b>" })).toBe(
      `/sources/${SOURCE}?signin=failed`,
    );
    expect(signinTarget({ ok: false })).toBe("/sources?signin=failed");
    expect(signinTarget({ ok: false, slug: "constructor", sourceId: SOURCE, reason: "toString" })).toBe(
      `/sources/${SOURCE}?signin=failed`,
    );
  });

  it("says what happened from the address, and nothing for a value it did not put there", () => {
    expect(signinNotice("ok")).toEqual(SIGNIN_OUTCOMES.ok);
    expect(signinNotice("not_completed", "app_missing")?.help).toMatch(/not set up on this deployment/);
    expect(signinNotice("not_completed", "<script>")).toEqual(SIGNIN_OUTCOMES.not_completed);
    expect(signinNotice("<script>alert(1)</script>")).toBeUndefined();
    expect(signinNotice("toString")).toBeUndefined();
    expect(signinNotice("denied", "hasOwnProperty")).toEqual(SIGNIN_OUTCOMES.denied);
    expect(signinNotice(undefined)).toBeUndefined();
  });

  it("knows when an OAuth source needs its owner to sign in", () => {
    const api = { auth_type: "oauth2", credential: false };
    expect(needsSignIn({ status: "needs_reauth", api })).toBe(true);
    expect(needsSignIn({ status: "active", api: { ...api, credential: true } })).toBe(false);
    expect(needsSignIn({ status: "needs_reauth", api: { ...api, credential: true } })).toBe(true);
    expect(needsSignIn({ status: "needs_reauth", api: { auth_type: "api_key", credential: false } })).toBe(false);
    expect(needsSignIn({ status: "active", api: null })).toBe(false);
    expect(needsSignIn({ status: "needs_reauth", api: null, database: { ...api, credential: false } })).toBe(true); // a warehouse
  });
});
