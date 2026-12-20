import type { Connector, ConnectorAuth } from "@dcs/api-client";
import { describe, expect, it } from "vitest";

import {
  authLabel,
  checkReason,
  connectBody,
  connectorLabel,
  credentialErrors,
  credentialValues,
  defaultStreams,
  keyAuths,
  readMode,
  readSettings,
  settingsForm,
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
    for (const code of ["unauthorized", "forbidden", "not_found", "rate_limited", "unreachable", "vendor_error", "invalid_settings", "blocked_address"]) {
      expect(checkReason(code)?.title).not.toBe("Stopped");
    }
    expect(checkReason("new_code")).toEqual({ title: "Stopped", help: "The sync stopped (new_code)." });
    expect(checkReason(undefined)).toBeUndefined();
  });
});
