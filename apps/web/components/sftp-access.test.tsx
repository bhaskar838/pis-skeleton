import type { SftpAccess, SftpKey } from "@dcs/api-client";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { publicKeyError, SftpAccessCard, type SftpAccessProps, sftpCommand } from "./ingest/sftp-access";

const ED25519 = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl ops@server";

function key(extra: Partial<SftpKey> = {}): SftpKey {
  return {
    id: "k1",
    name: "Accounts server",
    algorithm: "ssh-ed25519",
    fingerprint: "SHA256:Q7yDOmJ1k0S7mJrj3hEoQhk9jQ2xX0Wcbm8rC6Y1Gm4",
    created_at: new Date().toISOString(),
    last_used_at: null,
    ...extra,
  };
}

function access(extra: Partial<SftpAccess> = {}): SftpAccess {
  return { host: "sftp.dcs.local", port: 2222, username: "acme-traders", host_key: null, keys: [key()], ...extra };
}

function setup(props: Partial<SftpAccessProps> = {}) {
  const ok = (a: SftpAccess) => ({ ok: true as const, access: a });
  const addKey = vi.fn(async (input: { name: string; publicKey: string }) =>
    ok(access({ keys: [key(), key({ id: "k2", name: input.name })] })),
  );
  const revokeKey = vi.fn(async () => ok(access({ keys: [] })));
  render(<SftpAccessCard access={access()} canWrite addKey={addKey} revokeKey={revokeKey} {...props} />);
  return { addKey, revokeKey };
}

afterEach(() => vi.restoreAllMocks());

describe("sftpCommand", () => {
  it("adds -P only for a port other than 22", () => {
    expect(sftpCommand({ host: "sftp.dcs.local", port: 2222, username: "acme" })).toBe("sftp -P 2222 acme@sftp.dcs.local");
    expect(sftpCommand({ host: "sftp.dcs.app", port: 22, username: "acme" })).toBe("sftp acme@sftp.dcs.app");
  });
});

describe("publicKeyError", () => {
  it("accepts OpenSSH public key lines of the supported types", () => {
    expect(publicKeyError(ED25519)).toBeUndefined();
    expect(publicKeyError(`  ${ED25519}\n`)).toBeUndefined();
    expect(publicKeyError("ecdsa-sha2-nistp256 AAAAE2VjZHNhLXNoYTItbmlzdHAyNTY=")).toBeUndefined();
    expect(publicKeyError("ssh-rsa AAAAB3NzaC1yc2EAAAADAQABAAABAQ")).toBeUndefined();
  });

  it("explains what is wrong with anything else", () => {
    expect(publicKeyError("  ")).toMatch(/Paste a public key/);
    expect(publicKeyError("-----BEGIN OPENSSH PRIVATE KEY-----\nb3BlbnNzaC1rZXk=")).toMatch(/private key/);
    expect(publicKeyError(`${ED25519}\n${ED25519}`)).toMatch(/one line/);
    expect(publicKeyError("ssh-dss AAAAB3NzaC1kc3MAAACBAP")).toMatch(/starts with ssh-ed25519/);
  });
});

describe("SftpAccessCard", () => {
  it("shows how to connect and the server's fingerprint when it is set", () => {
    setup({ access: access({ host_key: "SHA256:aGVsbG8gd29ybGQgdGhpcyBpcyBhIGhvc3Qga2V5MTIz" }) });
    expect(screen.getByTestId("sftp-command")).toHaveTextContent("sftp -P 2222 acme-traders@sftp.dcs.local");
    expect(screen.getByTestId("sftp-host-key")).toHaveTextContent("SHA256:aGVsbG8gd29ybGQgdGhpcyBpcyBhIGhvc3Qga2V5MTIz");
    expect(screen.getByText("On")).toBeInTheDocument();
  });

  it("leaves out the fingerprint line when no host key is configured", () => {
    setup();
    expect(screen.queryByTestId("sftp-host-key")).not.toBeInTheDocument();
  });

  it("copies the command", async () => {
    const writeText = vi.fn(async () => undefined);
    Object.defineProperty(navigator, "clipboard", { value: { writeText }, configurable: true });
    setup();
    fireEvent.click(screen.getByRole("button", { name: "Copy" }));
    expect(await screen.findByRole("button", { name: "Copied" })).toBeInTheDocument();
    expect(writeText).toHaveBeenCalledWith("sftp -P 2222 acme-traders@sftp.dcs.local");
  });

  it("says so when the browser will not copy", async () => {
    Object.defineProperty(navigator, "clipboard", { value: { writeText: vi.fn(async () => Promise.reject(new Error("denied"))) }, configurable: true });
    setup();
    fireEvent.click(screen.getByRole("button", { name: "Copy" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(/Could not copy/);
  });

  it("lists the keys with their fingerprints and when they were last used", () => {
    setup({ access: access({ keys: [key(), key({ id: "k2", name: "Backup box", last_used_at: new Date().toISOString() })] }) });
    const list = screen.getByRole("list", { name: "SFTP keys" });
    expect(within(list).getAllByRole("listitem")).toHaveLength(2);
    expect(within(list).getByText(/not used yet/)).toBeInTheDocument();
    expect(within(list).getByText(/last sent a file/)).toBeInTheDocument();
    expect(within(list).getAllByText(/SHA256:Q7yDOmJ1k0S7mJrj3hEoQhk9jQ2xX0Wcbm8rC6Y1Gm4/)).toHaveLength(2);
  });

  it("adds a key and clears the form", async () => {
    const { addKey } = setup();
    fireEvent.change(screen.getByLabelText("Name"), { target: { value: "  Backup box " } });
    fireEvent.change(screen.getByLabelText("Public key"), { target: { value: `${ED25519}\n` } });
    fireEvent.click(screen.getByRole("button", { name: "Add key" }));
    await waitFor(() => expect(screen.getByText("Backup box")).toBeInTheDocument());
    expect(addKey).toHaveBeenCalledWith({ name: "Backup box", publicKey: ED25519 });
    expect(screen.getByLabelText("Name")).toHaveValue("");
    expect(screen.getByLabelText("Public key")).toHaveValue("");
  });

  it("checks the form before asking the server", () => {
    const { addKey } = setup();
    fireEvent.click(screen.getByRole("button", { name: "Add key" }));
    expect(screen.getByRole("alert")).toHaveTextContent("Give the key a name.");
    fireEvent.change(screen.getByLabelText("Name"), { target: { value: "Laptop" } });
    fireEvent.change(screen.getByLabelText("Public key"), { target: { value: "-----BEGIN OPENSSH PRIVATE KEY-----" } });
    fireEvent.click(screen.getByRole("button", { name: "Add key" }));
    expect(screen.getByRole("alert")).toHaveTextContent(/private key/);
    expect(addKey).not.toHaveBeenCalled();
  });

  it("shows the server's refusal and keeps what was typed", async () => {
    setup({ addKey: vi.fn(async () => ({ ok: false as const, error: "This key is already registered." })) });
    fireEvent.change(screen.getByLabelText("Name"), { target: { value: "Laptop" } });
    fireEvent.change(screen.getByLabelText("Public key"), { target: { value: ED25519 } });
    fireEvent.click(screen.getByRole("button", { name: "Add key" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("This key is already registered.");
    expect(screen.getByLabelText("Name")).toHaveValue("Laptop");
  });

  it("asks before removing a key, and can keep it", async () => {
    const { revokeKey } = setup();
    fireEvent.click(screen.getByRole("button", { name: "Remove Accounts server" }));
    expect(screen.getByText("It stops working at once.")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Keep" }));
    expect(screen.queryByText("It stops working at once.")).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Remove Accounts server" }));
    fireEvent.click(screen.getByRole("button", { name: "Remove" }));
    await waitFor(() => expect(screen.getByText(/No keys yet\. Add one below/)).toBeInTheDocument());
    expect(revokeKey).toHaveBeenCalledWith("k1");
    expect(screen.getByText("No keys yet")).toBeInTheDocument(); // the badge
  });

  it("is read-only for roles without sources:write", () => {
    setup({ canWrite: false, access: access({ keys: [] }) });
    expect(screen.queryByRole("form", { name: "Add an SFTP key" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Remove/ })).not.toBeInTheDocument();
    expect(screen.getByText(/owner, admin or data manager can add one/)).toBeInTheDocument();
  });
});
