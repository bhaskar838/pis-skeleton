import type { InboundAddress } from "@dcs/api-client";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { EmailIn, type EmailInProps, senderEntryError } from "./ingest/email-in";

function address(extra: Partial<InboundAddress> = {}): InboundAddress {
  return {
    id: "a1",
    source_id: "s1",
    address: "acme-traders.abcdefghijkl@in.dcs.local",
    local_part: "acme-traders.abcdefghijkl",
    domain: "in.dcs.local",
    allowed_senders: ["@vendor.example"],
    status: "active",
    created_at: new Date().toISOString(),
    rotated_at: null,
    last_received_at: null,
    last_refused_at: null,
    last_refused_reason: null,
    refused_count: 0,
    ...extra,
  };
}

function setup(props: Partial<EmailInProps> = {}) {
  const ok = (a: InboundAddress) => ({ ok: true as const, address: a });
  const create = vi.fn(async () => ok(address()));
  const rotate = vi.fn(async () => ok(address({ address: "acme-traders.mnopqrstuvwx@in.dcs.local" })));
  const saveSenders = vi.fn(async (senders: string[]) => ok(address({ allowed_senders: senders })));
  const setStatus = vi.fn(async (status: "active" | "disabled") => ok(address({ status })));
  render(
    <EmailIn address={address()} canWrite create={create} rotate={rotate} saveSenders={saveSenders} setStatus={setStatus} {...props} />,
  );
  return { create, rotate, saveSenders, setStatus };
}

afterEach(() => vi.restoreAllMocks());

describe("EmailIn", () => {
  it("offers to create an address when the organisation has none", async () => {
    const { create } = setup({ address: null });
    fireEvent.click(screen.getByRole("button", { name: "Create an address" }));
    await waitFor(() => expect(screen.getByTestId("inbound-address")).toHaveTextContent("acme-traders.abcdefghijkl@in.dcs.local"));
    expect(create).toHaveBeenCalledOnce();
  });

  it("tells read-only roles who can create it", () => {
    setup({ address: null, canWrite: false });
    expect(screen.queryByRole("button", { name: "Create an address" })).not.toBeInTheDocument();
    expect(screen.getByText(/owner, admin or data manager/)).toBeInTheDocument();
  });

  it("shows the error when creating fails", async () => {
    setup({ address: null, create: vi.fn(async () => ({ ok: false as const, error: "Not allowed." })) });
    fireEvent.click(screen.getByRole("button", { name: "Create an address" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Not allowed.");
  });

  it("copies the address", async () => {
    const writeText = vi.fn(async () => undefined);
    Object.defineProperty(navigator, "clipboard", { value: { writeText }, configurable: true });
    setup();
    fireEvent.click(screen.getByRole("button", { name: "Copy" }));
    expect(await screen.findByRole("button", { name: "Copied" })).toBeInTheDocument();
    expect(writeText).toHaveBeenCalledWith("acme-traders.abcdefghijkl@in.dcs.local");
  });

  it("says so when the browser will not copy", async () => {
    Object.defineProperty(navigator, "clipboard", { value: { writeText: vi.fn(async () => Promise.reject(new Error("denied"))) }, configurable: true });
    setup();
    fireEvent.click(screen.getByRole("button", { name: "Copy" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(/Could not copy/);
  });

  it("adds and removes allowed senders", async () => {
    const { saveSenders } = setup();
    const list = screen.getByRole("list", { name: "Allowed senders" });
    expect(within(list).getByText("@vendor.example")).toBeInTheDocument();

    fireEvent.change(screen.getByLabelText("Address or domain to allow"), { target: { value: " AP@Supplier.example " } });
    fireEvent.click(screen.getByRole("button", { name: "Allow" }));
    await waitFor(() => expect(within(list).getByText("ap@supplier.example")).toBeInTheDocument());
    expect(saveSenders).toHaveBeenLastCalledWith(["@vendor.example", "ap@supplier.example"]);
    expect(screen.getByLabelText("Address or domain to allow")).toHaveValue("");

    const remove = screen.getByRole("button", { name: "Remove @vendor.example" });
    await waitFor(() => expect(remove).toBeEnabled()); // the transition ends just after the new list renders
    fireEvent.click(remove);
    await waitFor(() => expect(within(list).queryByText("@vendor.example")).not.toBeInTheDocument());
    expect(saveSenders).toHaveBeenLastCalledWith(["ap@supplier.example"]);
  });

  it("checks an entry before sending it", () => {
    const { saveSenders } = setup();
    fireEvent.change(screen.getByLabelText("Address or domain to allow"), { target: { value: "vendor.example" } });
    fireEvent.click(screen.getByRole("button", { name: "Allow" }));
    expect(screen.getByRole("alert")).toHaveTextContent(/whole domain/);
    expect(saveSenders).not.toHaveBeenCalled();
  });

  it("gets a new address only after confirming", async () => {
    const { rotate } = setup();
    fireEvent.click(screen.getByRole("button", { name: "New address" }));
    expect(screen.getByText(/stops working at once/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Keep this one" }));
    expect(rotate).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole("button", { name: "New address" }));
    fireEvent.click(screen.getByRole("button", { name: "Get a new address" }));
    await waitFor(() => expect(screen.getByTestId("inbound-address")).toHaveTextContent("acme-traders.mnopqrstuvwx@in.dcs.local"));
    expect(rotate).toHaveBeenCalledOnce();
    expect(screen.queryByText(/stops working at once/)).not.toBeInTheDocument();
  });

  it("turns the address off and on", async () => {
    const { setStatus } = setup();
    fireEvent.click(screen.getByRole("button", { name: "Turn off" }));
    expect(await screen.findByText("Turned off")).toBeInTheDocument();
    expect(setStatus).toHaveBeenLastCalledWith("disabled");
    const turnOn = screen.getByRole("button", { name: "Turn on" });
    await waitFor(() => expect(turnOn).toBeEnabled());
    fireEvent.click(turnOn);
    expect(await screen.findByText("On")).toBeInTheDocument();
    expect(setStatus).toHaveBeenLastCalledWith("active");
  });

  it("reports the last message received and refused", () => {
    const hourAgo = new Date(Date.now() - 3_600_000).toISOString();
    setup({
      address: address({ last_received_at: hourAgo, last_refused_at: hourAgo, last_refused_reason: "sender-not-allowed", refused_count: 3 }),
    });
    const activity = screen.getByRole("region", { name: "Recent activity" });
    expect(activity).toHaveTextContent(/Last message received/);
    expect(activity).toHaveTextContent(/not a member of your organisation/);
    expect(activity).toHaveTextContent("3 refused in total.");
  });

  it("is read-only without sources:write", () => {
    setup({ canWrite: false });
    expect(screen.getByText("No messages received yet.")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Allow" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Remove/ })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Turn off" })).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Copy" })).toBeInTheDocument();
  });
});

describe("senderEntryError", () => {
  it("accepts mailboxes and @domains, once", () => {
    expect(senderEntryError("ap@vendor.example", [])).toBeUndefined();
    expect(senderEntryError("@vendor.example", [])).toBeUndefined();
    expect(senderEntryError("  ", [])).toMatch(/Enter/);
    expect(senderEntryError("vendor", [])).toMatch(/whole domain/);
    expect(senderEntryError("AP@Vendor.example", ["ap@vendor.example"])).toBe("Already on the list.");
  });
});
