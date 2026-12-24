import type { Connector, DiscoveredStream, Source } from "@dcs/api-client";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import {
  ConnectionSettings,
  ScheduleSettings,
  SignInControl,
  StreamSettings,
  SyncControls,
  WebhookSettings,
} from "./sources/api-source-controls";
import { ConnectApiSource } from "./sources/connect-api-source";
import { RetryButton } from "./sources/retry-button";
import { pauseEffect, SourceSettings } from "./sources/source-settings";

const push = vi.fn();
vi.mock("next/navigation", () => ({ useRouter: () => ({ push, refresh: vi.fn() }) }));

function source(extra: Partial<Source> = {}): Source {
  return {
    id: "s1",
    name: "File uploads",
    channel: "upload",
    status: "active",
    created_at: "2026-12-01T10:00:00Z",
    files: 3,
    runs: 3,
    rows: 120,
    problems: 1,
    last_success_at: "2026-12-06T09:00:00Z",
    last_run: null,
    ...extra,
  };
}

describe("pauseEffect", () => {
  it("says what pausing stops on each channel", () => {
    expect(pauseEffect("email")).toMatch(/refused and bounced/);
    expect(pauseEffect("sftp")).toMatch(/new files are refused/);
    expect(pauseEffect("upload")).toMatch(/upload files/);
    expect(pauseEffect("api")).toMatch(/stops syncing/);
    expect(pauseEffect("database")).toMatch(/stops syncing/);
    expect(pauseEffect("browser")).toMatch(/No new data/);
  });
});

describe("SourceSettings", () => {
  it("renames the source", async () => {
    const update = vi.fn(async (_id: string, patch: { name?: string }) => ({ ok: true as const, source: source({ name: patch.name ?? "" }) }));
    render(<SourceSettings source={source()} canWrite update={update} />);
    const save = screen.getByRole("button", { name: "Save name" });
    expect(save).toBeDisabled(); // unchanged
    fireEvent.change(screen.getByLabelText("Source name"), { target: { value: "Shop files" } });
    fireEvent.click(save);
    expect(await screen.findByText("Name saved.")).toBeInTheDocument();
    expect(update).toHaveBeenCalledWith("s1", { name: "Shop files" });
  });

  it("pauses and resumes, and shows the API's refusal", async () => {
    const update = vi
      .fn()
      .mockResolvedValueOnce({ ok: true, source: source({ status: "paused" }) })
      .mockResolvedValueOnce({ ok: false, error: "Another source already has this name." });
    render(<SourceSettings source={source({ channel: "email" })} canWrite update={update} />);
    expect(screen.getByText(/refused and bounced/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Pause" }));
    expect(await screen.findByText("Source paused.")).toBeInTheDocument();
    expect(update).toHaveBeenCalledWith("s1", { status: "paused" });
    expect(screen.getByText(/takes no new files/)).toBeInTheDocument();
    const resume = screen.getByRole("button", { name: "Resume" });
    await waitFor(() => expect(resume).toBeEnabled()); // the first save has finished
    fireEvent.click(resume);
    expect(await screen.findByRole("alert")).toHaveTextContent("Another source already has this name.");
  });

  it("is read-only without sources:write", () => {
    render(<SourceSettings source={source()} canWrite={false} update={vi.fn()} />);
    expect(screen.getByText(/Owners, admins and data managers can change them/)).toBeInTheDocument();
    expect(screen.getByLabelText("Source name")).toBeDisabled();
    expect(screen.queryByRole("button", { name: "Pause" })).not.toBeInTheDocument();
  });
});

describe("RetryButton", () => {
  it("opens the new run", async () => {
    const retry = vi.fn(async () => ({ ok: true as const, runId: "r2" }));
    render(<RetryButton sourceId="s1" runId="r1" retry={retry} />);
    fireEvent.click(screen.getByRole("button", { name: "Run again" }));
    await waitFor(() => expect(push).toHaveBeenCalledWith("/sources/s1/runs/r2"));
    expect(retry).toHaveBeenCalledWith("s1", "r1");
  });

  it("explains a refusal", async () => {
    const retry = vi.fn(async () => ({ ok: false as const, error: "This file has run 4 times; DCS staff will look at it." }));
    render(<RetryButton sourceId="s1" runId="r1" retry={retry} />);
    fireEvent.click(screen.getByRole("button", { name: "Run again" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("DCS staff will look at it");
  });
});

// ---------------------------------------------------------------- API sources (S-03, S-08; P4-T9a)

const CONNECTOR: Connector = {
  connector: "razorpay",
  version: "1.0.0",
  auth: [
    {
      type: "api_key_pair",
      fields: [
        { name: "key_id", title: "Key ID", secret: false, pattern: "^rzp_(live|test)_[A-Za-z0-9]{6,40}$", max_length: 64 },
        { name: "key_secret", title: "Key secret", secret: true, max_length: 128 },
      ],
      help: "In the Razorpay Dashboard: Account & Settings, then API Keys.",
    },
  ],
  config_schema: { type: "object", properties: { start_date: { type: "string", title: "Read data from", format: "date" } } },
  hosts: [],
  streams: [
    { name: "payments", title: "Payments", description: "Every payment attempt.", primary_key: ["id"], cursor_field: "created_at", default: true },
    { name: "settlements", title: "Settlements", primary_key: ["id"], cursor_field: null, default: false },
  ],
};

function apiSource(extra: Partial<Source> = {}): Source {
  return source({
    id: "a1",
    name: "Razorpay",
    channel: "api",
    files: 0,
    api: {
      connector: "razorpay",
      auth_type: "api_key_pair",
      settings: { start_date: "2026-01-01" },
      streams: ["payments"],
      credential: true,
      credential_updated_at: "2026-12-18T10:00:00Z",
    },
    ...extra,
  });
}

function typeKeys(id = "rzp_test_ABC123def", secret = "s3cret") {
  fireEvent.change(screen.getByLabelText("Key ID"), { target: { value: id } });
  fireEvent.change(screen.getByLabelText("Key secret"), { target: { value: secret } });
}

describe("ConnectApiSource", () => {
  function setup(checkOk = true) {
    const connect = vi.fn(async () => ({ ok: true as const, source: apiSource() }));
    const check = vi.fn(async () => ({ ok: true as const, check: { ok: checkOk, reason: checkOk ? null : "unauthorized" } }));
    const sync = vi.fn(async () => ({ ok: true as const, runId: "r9" }));
    const saveCredential = vi.fn(async () => ({ ok: true as const, source: apiSource() }));
    render(
      <ConnectApiSource
        connector={CONNECTOR}
        connect={connect}
        check={check}
        sync={sync}
        saveCredential={saveCredential}
        startSignIn={vi.fn()}
      />,
    );
    return { connect, check, sync, saveCredential };
  }

  it("draws the form from the spec: a secret is a password, the default streams are chosen", () => {
    setup();
    expect(screen.getByLabelText("Source name")).toHaveValue("Razorpay");
    expect(screen.getByLabelText("Key secret")).toHaveAttribute("type", "password");
    expect(screen.getByLabelText("Key ID")).toHaveAttribute("type", "text");
    expect(screen.getByText(/Account & Settings/)).toBeInTheDocument();
    expect(screen.getByLabelText(/Read data from/)).toHaveAttribute("type", "date");
    expect(screen.getByLabelText("Payments")).toBeChecked();
    expect(screen.getByLabelText("Settlements")).not.toBeChecked();
  });

  it("checks the fields before sending anything", async () => {
    const { connect } = setup();
    typeKeys("not-a-key", "");
    fireEvent.click(screen.getByLabelText("Payments"));
    fireEvent.click(screen.getByRole("button", { name: "Connect and test" }));
    expect(await screen.findByText("This does not look like a key id.")).toBeInTheDocument();
    expect(screen.getByText("Required.")).toBeInTheDocument();
    expect(screen.getByText("Choose at least one kind of data to read.")).toBeInTheDocument();
    expect(connect).not.toHaveBeenCalled();
  });

  it("connects, tests the sign-in, forgets the credential and syncs now", async () => {
    const { connect, check, sync } = setup();
    typeKeys();
    fireEvent.change(screen.getByLabelText(/Read data from/), { target: { value: "2026-01-01" } });
    fireEvent.click(screen.getByLabelText("Settlements"));
    fireEvent.click(screen.getByRole("button", { name: "Connect and test" }));
    expect(await screen.findByText("Signed in: DCS can read your data.")).toBeInTheDocument();
    expect(connect).toHaveBeenCalledWith({
      channel: "api",
      connector: "razorpay",
      auth_type: "api_key_pair",
      credentials: { key_id: "rzp_test_ABC123def", key_secret: "s3cret" },
      name: "Razorpay",
      settings: { start_date: "2026-01-01" },
      streams: ["payments", "settlements"],
    });
    expect(check).toHaveBeenCalledWith("a1");
    expect(document.body.textContent).not.toContain("s3cret");
    const syncNow = screen.getByRole("button", { name: "Sync now" });
    await waitFor(() => expect(syncNow).toBeEnabled()); // the connect transition has finished
    fireEvent.click(syncNow);
    await waitFor(() => expect(push).toHaveBeenCalledWith("/sources/a1/runs/r9"));
    expect(sync).toHaveBeenCalledWith("a1");
  });

  it("asks for the credential again when the app refuses it", async () => {
    const { check, saveCredential } = setup(false);
    typeKeys();
    fireEvent.click(screen.getByRole("button", { name: "Connect and test" }));
    expect(await screen.findByText("Sign-in refused")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Sync now" })).toBeDisabled();
    check.mockResolvedValueOnce({ ok: true, check: { ok: true, reason: null } });
    typeKeys("rzp_live_ZZZ999yyy", "n3w");
    const again = screen.getByRole("button", { name: "Save and test again" });
    await waitFor(() => expect(again).toBeEnabled());
    fireEvent.click(again);
    expect(await screen.findByText("Signed in: DCS can read your data.")).toBeInTheDocument();
    expect(saveCredential).toHaveBeenCalledWith("a1", { credentials: { key_id: "rzp_live_ZZZ999yyy", key_secret: "n3w" } });
  });

  it("shows the API's refusal to connect", async () => {
    const connect = vi.fn(async () => ({ ok: false as const, error: "Another source already has this name." }));
    render(
      <ConnectApiSource connector={CONNECTOR} connect={connect} check={vi.fn()} sync={vi.fn()} saveCredential={vi.fn()} startSignIn={vi.fn()} />,
    );
    typeKeys();
    fireEvent.click(screen.getByRole("button", { name: "Connect and test" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Another source already has this name.");
  });

  it("says when a connector has no sign-in DCS offers", () => {
    render(
      <ConnectApiSource
        connector={{ ...CONNECTOR, auth: [{ type: "oauth2" }] }}
        connect={vi.fn()}
        check={vi.fn()}
        sync={vi.fn()}
        saveCredential={vi.fn()}
        startSignIn={vi.fn()}
      />,
    );
    expect(screen.getByText(/no way to sign in that DCS offers/)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Connect/ })).not.toBeInTheDocument();
  });

  describe("with OAuth (P4-T5b2)", () => {
    const HUBSPOT: Connector = { ...CONNECTOR, connector: "hubspot", auth: [{ type: "oauth2", provider: "hubspot" }] };
    const created = apiSource({ id: "h1", name: "Hubspot", status: "needs_reauth" });

    it("says the vendor has not approved DCS's app yet, offers files and connects nothing (ADR-0137)", () => {
      const connect = vi.fn();
      const amazon: Connector = {
        ...CONNECTOR,
        connector: "amazon_seller",
        auth: [{ type: "oauth2", provider: "amazon", awaiting_approval: true }],
      };
      render(
        <ConnectApiSource
          connector={amazon}
          connect={connect}
          check={vi.fn()}
          sync={vi.fn()}
          saveCredential={vi.fn()}
          startSignIn={vi.fn()}
          navigate={vi.fn()}
        />,
      );
      expect(screen.getByText(/has not approved DCS's yet/)).toBeInTheDocument();
      expect(screen.getByRole("link", { name: "upload Amazon's reports as files" })).toHaveAttribute("href", "/sources/upload");
      expect(screen.getByRole("button", { name: "Connect and sign in with Amazon" })).toBeDisabled();
      expect(screen.queryByText(/DCS never sees your password/)).not.toBeInTheDocument();
    });

    it("creates the source without a credential and sends the browser to the provider's page", async () => {
      const connect = vi.fn(async () => ({ ok: true as const, source: created }));
      const startSignIn = vi.fn(async () => ({ ok: true as const, url: "https://app.hubspot.com/oauth/authorize?state=s" }));
      const navigate = vi.fn();
      const check = vi.fn();
      render(
        <ConnectApiSource
          connector={HUBSPOT}
          connect={connect}
          check={check}
          sync={vi.fn()}
          saveCredential={vi.fn()}
          startSignIn={startSignIn}
          navigate={navigate}
        />,
      );
      expect(screen.getByText(/DCS never sees your password/)).toBeInTheDocument();
      expect(screen.queryByLabelText("Key secret")).not.toBeInTheDocument();
      fireEvent.click(screen.getByRole("button", { name: "Connect and sign in with HubSpot" }));
      await waitFor(() => expect(navigate).toHaveBeenCalledWith("https://app.hubspot.com/oauth/authorize?state=s"));
      expect(connect).toHaveBeenCalledWith({
        channel: "api",
        connector: "hubspot",
        auth_type: "oauth2",
        name: "Hubspot",
        settings: {},
        streams: ["payments"],
      });
      expect(startSignIn).toHaveBeenCalledWith("h1", "hubspot");
      expect(check).not.toHaveBeenCalled(); // nothing to test before the sign-in
    });

    it("keeps the source and offers the sign-in again when it cannot start", async () => {
      const startSignIn = vi
        .fn()
        .mockResolvedValueOnce({ ok: false, error: "DCS's HubSpot app is not set up on this deployment yet." })
        .mockResolvedValueOnce({ ok: true, url: "https://app.hubspot.com/oauth/authorize?state=t" });
      const navigate = vi.fn();
      render(
        <ConnectApiSource
          connector={HUBSPOT}
          connect={vi.fn(async () => ({ ok: true as const, source: created }))}
          check={vi.fn()}
          sync={vi.fn()}
          saveCredential={vi.fn()}
          startSignIn={startSignIn}
          navigate={navigate}
        />,
      );
      fireEvent.click(screen.getByRole("button", { name: "Connect and sign in with HubSpot" }));
      expect(await screen.findByRole("alert")).toHaveTextContent("not set up on this deployment");
      expect(screen.getByRole("link", { name: "Open the source" })).toHaveAttribute("href", "/sources/h1");
      const again = screen.getByRole("button", { name: "Sign in with HubSpot" });
      await waitFor(() => expect(again).toBeEnabled());
      fireEvent.click(again);
      await waitFor(() => expect(navigate).toHaveBeenCalledWith("https://app.hubspot.com/oauth/authorize?state=t"));
    });
  });
});

describe("SignInControl", () => {
  it("starts the sign-in and goes to the provider's page, or says why not", async () => {
    const start = vi
      .fn()
      .mockResolvedValueOnce({ ok: false, error: "The organisation is not ready to connect sources." })
      .mockResolvedValueOnce({ ok: true, url: "http://localhost:8090/oauth/hubspot/authorize?state=s" });
    const navigate = vi.fn();
    render(<SignInControl sourceId="h1" provider="hubspot" start={start} navigate={navigate} />);
    fireEvent.click(screen.getByRole("button", { name: "Sign in with HubSpot" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("not ready");
    expect(navigate).not.toHaveBeenCalled();
    const button = screen.getByRole("button", { name: "Sign in with HubSpot" });
    await waitFor(() => expect(button).toBeEnabled());
    fireEvent.click(button);
    await waitFor(() => expect(navigate).toHaveBeenCalledWith("http://localhost:8090/oauth/hubspot/authorize?state=s"));
    expect(start).toHaveBeenCalledWith("h1", "hubspot");
  });
});

describe("SyncControls", () => {
  it("syncs now, or opens the sync already under way", async () => {
    const sync = vi
      .fn()
      .mockResolvedValueOnce({ ok: true, runId: "r1" })
      .mockResolvedValueOnce({ ok: false, error: "A sync is already running.", runId: "r0" });
    render(<SyncControls sourceId="a1" ready sync={sync} check={vi.fn()} />);
    fireEvent.click(screen.getByRole("button", { name: "Sync now" }));
    await waitFor(() => expect(push).toHaveBeenCalledWith("/sources/a1/runs/r1"));
    await waitFor(() => expect(screen.getByRole("button", { name: "Sync now" })).toBeEnabled());
    fireEvent.click(screen.getByRole("button", { name: "Sync now" }));
    await waitFor(() => expect(push).toHaveBeenCalledWith("/sources/a1/runs/r0"));
  });

  it("tests the sign-in and words a refusal", async () => {
    const check = vi.fn(async () => ({ ok: true as const, check: { ok: false, reason: "forbidden" } }));
    render(<SyncControls sourceId="a1" ready={false} sync={vi.fn()} check={check} />);
    expect(screen.getByRole("button", { name: "Sync now" })).toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: "Test sign-in" }));
    expect(await screen.findByText("Not allowed")).toBeInTheDocument();
    expect(screen.getByText(/plan may not read this data/)).toBeInTheDocument();
  });
});

describe("StreamSettings", () => {
  const streams: DiscoveredStream[] = CONNECTOR.streams.map((s) => ({ ...s, chosen: s.name === "payments" }));

  it("saves the streams a source reads", async () => {
    const save = vi.fn(async () => ({ ok: true as const, source: apiSource() }));
    render(<StreamSettings sourceId="a1" streams={streams} canWrite save={save} />);
    const button = screen.getByRole("button", { name: "Save" });
    expect(button).toBeDisabled(); // unchanged
    fireEvent.click(screen.getByLabelText("Settlements"));
    fireEvent.click(button);
    expect(await screen.findByText(/The next sync reads these/)).toBeInTheDocument();
    expect(save).toHaveBeenCalledWith("a1", { streams: ["payments", "settlements"] });
  });

  it("needs one stream at least, and is read-only without sources:write", () => {
    const { unmount } = render(<StreamSettings sourceId="a1" streams={streams} canWrite save={vi.fn()} />);
    fireEvent.click(screen.getByLabelText("Payments"));
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(screen.getByText("Choose at least one kind of data to read.")).toBeInTheDocument();
    unmount();
    render(<StreamSettings sourceId="a1" streams={streams} canWrite={false} save={vi.fn()} />);
    expect(screen.getByLabelText("Payments")).toBeDisabled();
    expect(screen.queryByRole("button", { name: "Save" })).not.toBeInTheDocument();
  });
});

describe("ConnectionSettings", () => {
  it("starts from the source's settings and saves them", async () => {
    const save = vi.fn(async () => ({ ok: true as const, source: apiSource() }));
    render(<ConnectionSettings source={apiSource()} connector={CONNECTOR} canWrite save={save} />);
    const date = screen.getByLabelText(/Read data from/);
    expect(date).toHaveValue("2026-01-01");
    fireEvent.change(date, { target: { value: "2025-06-01" } });
    fireEvent.click(screen.getByRole("button", { name: "Save settings" }));
    expect(await screen.findByText(/Settings saved/)).toBeInTheDocument();
    expect(save).toHaveBeenCalledWith("a1", { settings: { start_date: "2025-06-01" } });
  });

  it("replaces the credential and clears the form", async () => {
    const save = vi.fn(async () => ({ ok: true as const, source: apiSource() }));
    render(<ConnectionSettings source={apiSource()} connector={CONNECTOR} canWrite save={save} />);
    fireEvent.click(screen.getByRole("button", { name: "Save credential" }));
    expect(screen.getAllByText("Required.")).toHaveLength(2);
    expect(save).not.toHaveBeenCalled();
    typeKeys();
    fireEvent.click(screen.getByRole("button", { name: "Save credential" }));
    expect(await screen.findByText(/Credential replaced/)).toBeInTheDocument();
    expect(save).toHaveBeenCalledWith("a1", { credentials: { key_id: "rzp_test_ABC123def", key_secret: "s3cret" } });
    expect(screen.getByLabelText("Key secret")).toHaveValue("");
  });

  it("offers an OAuth source a new sign-in instead of a credential form", async () => {
    const hubspot: Connector = { ...CONNECTOR, connector: "hubspot", auth: [{ type: "oauth2", provider: "hubspot" }] };
    const keyed = apiSource().api;
    if (!keyed) throw new Error("an API source has its connection");
    const oauthSource = apiSource({ api: { ...keyed, connector: "hubspot", auth_type: "oauth2" } });
    const start = vi.fn(async () => ({ ok: true as const, url: "https://app.hubspot.com/oauth/authorize" }));
    const { unmount } = render(<ConnectionSettings source={oauthSource} connector={hubspot} canWrite save={vi.fn()} startSignIn={start} />);
    expect(screen.getByText("Sign in again")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Sign in with HubSpot" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Save credential" })).not.toBeInTheDocument();
    unmount();
    render(<ConnectionSettings source={oauthSource} connector={hubspot} canWrite={false} save={vi.fn()} startSignIn={start} />);
    expect(screen.queryByRole("button", { name: "Sign in with HubSpot" })).not.toBeInTheDocument();
  });

  it("offers no credential form without sources:write", () => {
    render(<ConnectionSettings source={apiSource()} connector={CONNECTOR} canWrite={false} save={vi.fn()} />);
    expect(screen.queryByRole("button", { name: "Save credential" })).not.toBeInTheDocument();
    expect(screen.getByLabelText(/Read data from/)).toBeDisabled();
  });
});

describe("ScheduleSettings (P4-T6a)", () => {
  const schedule = { kind: "default" as const, every_minutes: 60, default_minutes: 60, min_minutes: 60, paused: false };

  it("saves an interval of the source's own, from those the panel allows", async () => {
    const save = vi.fn(async () => ({
      ok: true as const,
      source: source({ channel: "api", schedule: { ...schedule, kind: "custom", every_minutes: 360 } }),
    }));
    render(<ScheduleSettings sourceId="a1" schedule={schedule} canWrite save={save} />);
    expect(screen.getAllByText("Every hour (the default)")).toHaveLength(2); // what runs now, and the default's choice
    const button = screen.getByRole("button", { name: "Save" });
    expect(button).toBeDisabled(); // unchanged
    fireEvent.click(screen.getByLabelText("Its own interval"));
    const interval = screen.getByLabelText("Interval");
    expect([...interval.querySelectorAll("option")].map((o) => o.textContent)).toEqual([
      "hour",
      "2 hours",
      "3 hours",
      "6 hours",
      "12 hours",
      "day",
    ]);
    fireEvent.change(interval, { target: { value: "360" } });
    fireEvent.click(button);
    expect(await screen.findByText(/The schedule follows/)).toBeInTheDocument();
    expect(save).toHaveBeenCalledWith("a1", { kind: "custom", every_minutes: 360 });
    expect(screen.getByText("Every 6 hours")).toBeInTheDocument();
  });

  it("turns scheduled syncs off, and shows the API's refusal", async () => {
    const save = vi.fn(async () => ({ ok: false as const, error: "This source cannot be changed now." }));
    render(<ScheduleSettings sourceId="a1" schedule={schedule} canWrite save={save} />);
    fireEvent.click(screen.getByLabelText("Only when someone syncs it"));
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(await screen.findByText("This source cannot be changed now.")).toBeInTheDocument();
    expect(save).toHaveBeenCalledWith("a1", { kind: "off" });
  });

  it("is read-only without sources:write", () => {
    render(<ScheduleSettings sourceId="a1" schedule={{ ...schedule, paused: true }} canWrite={false} save={vi.fn()} />);
    expect(screen.getByText("Every hour (the default), paused")).toBeInTheDocument();
    expect(screen.getByLabelText("Only when someone syncs it")).toBeDisabled();
    expect(screen.queryByRole("button", { name: "Save" })).not.toBeInTheDocument();
  });
});

describe("WebhookSettings (P4-T6c)", () => {
  const hooks = { streams: ["payments", "refunds"], header: "X-Razorpay-Signature" };
  const URL = "https://api.dcs.example/v1/hooks/razorpay/o1/s1";
  const made = { url: URL, secret: "s3cr3t-value", header: "X-Razorpay-Signature" };

  it("makes a signing secret and shows it once, with the address", async () => {
    const create = vi.fn(async () => ({ ok: true as const, webhook: made }));
    render(<WebhookSettings sourceId="s1" app="Razorpay" hooks={hooks} webhook={null} canWrite create={create} />);
    expect(screen.getByText(/as soon as payments and refunds change/)).toBeInTheDocument();
    expect(screen.queryByTestId("webhook-url")).toBeNull(); // no address until DCS holds a secret
    fireEvent.click(screen.getByRole("button", { name: "Make a signing secret" }));
    expect(await screen.findByTestId("webhook-secret")).toHaveTextContent("s3cr3t-value");
    expect(screen.getByTestId("webhook-url")).toHaveTextContent(URL);
    expect(screen.getByText(/X-Razorpay-Signature/)).toBeInTheDocument();
    expect(create).toHaveBeenCalledWith("s1");
    fireEvent.click(screen.getByRole("button", { name: "Done" }));
    expect(screen.queryByTestId("webhook-secret")).toBeNull();
    expect(screen.queryByText("s3cr3t-value")).toBeNull();
  });

  it("asks before a new secret replaces the one the app has", async () => {
    const create = vi.fn(async () => ({ ok: false as const, error: "This source cannot be changed now." }));
    const webhook = { url: URL, secret_at: "2026-12-19T10:00:00Z" };
    render(<WebhookSettings sourceId="s1" app="Razorpay" hooks={hooks} webhook={webhook} canWrite create={create} />);
    expect(screen.getByTestId("webhook-url")).toHaveTextContent(URL);
    expect(screen.getByText(/Signing secret made/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Replace the signing secret" }));
    expect(screen.getByText(/replaces the one Razorpay has now/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Keep the current one" }));
    expect(create).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Replace the signing secret" }));
    fireEvent.click(screen.getByRole("button", { name: "Make a new secret" }));
    expect(await screen.findByText("This source cannot be changed now.")).toBeInTheDocument();
    expect(create).toHaveBeenCalledTimes(1);
  });

  it("copies the address", async () => {
    const writeText = vi.fn(async () => undefined);
    Object.defineProperty(navigator, "clipboard", { value: { writeText }, configurable: true });
    const webhook = { url: URL, secret_at: "2026-12-19T10:00:00Z" };
    render(<WebhookSettings sourceId="s1" app="Razorpay" hooks={hooks} webhook={webhook} canWrite create={vi.fn()} />);
    fireEvent.click(screen.getByRole("button", { name: "Copy address" }));
    await waitFor(() => expect(writeText).toHaveBeenCalledWith(URL));
    expect(await screen.findByRole("button", { name: "Copied" })).toBeInTheDocument();
  });

  it("shows a reader the address but no controls", () => {
    const webhook = { url: URL, secret_at: "2026-12-19T10:00:00Z" };
    render(<WebhookSettings sourceId="s1" app="Razorpay" hooks={hooks} webhook={webhook} canWrite={false} create={vi.fn()} />);
    expect(screen.getByTestId("webhook-url")).toBeInTheDocument();
    expect(screen.getByText(/can set up webhooks/)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /signing secret/ })).toBeNull();
  });
});

