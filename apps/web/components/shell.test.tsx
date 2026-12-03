import type { Me, Membership } from "@dcs/api-client";
import { act, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const refresh = vi.fn();
const redirect = vi.fn();
vi.mock("next/navigation", () => ({
  usePathname: () => "/",
  useRouter: () => ({ refresh }),
  redirect: (url: string) => redirect(url),
}));
vi.mock("@/app/actions", () => ({ signOutAction: vi.fn(), switchOrg: vi.fn() }));

const { ApiState } = await import("./api-state");
const { t } = await import("@/lib/i18n");
const { OrgSwitcher } = await import("./shell/org-switcher");
const { Topbar } = await import("./shell/topbar");
const { NotificationBell, ProvisioningSteps } = await import("./shell/live");

const membership = {
  org_id: "org-1",
  org_name: "Northwind Fitness",
  role: "owner",
  permissions: ["org:read"],
  region: "ap-south-1",
  org_status: "active",
} as unknown as Membership;
const other = { ...membership, org_id: "org-2", org_name: "Kesari Naturals", role: "analyst" } as unknown as Membership;
const me = { user: { id: "u1", email: "owner@example.test", name: "Asha" }, memberships: [membership, other] } as unknown as Me;

function problem(status: number, detail = "Something specific") {
  return { ok: false as const, status, problem: { type: "about:blank", title: "x", status, detail } };
}

describe("ApiState", () => {
  it("renders nothing for a success and the right state for each failure", () => {
    const { container, rerender } = render(<ApiState result={{ ok: true, status: 200, data: {} }} />);
    expect(container).toBeEmptyDOMElement();
    rerender(<ApiState result={problem(403)} />);
    expect(screen.getByText(t("state.forbidden.title"))).toBeInTheDocument();
    rerender(<ApiState result={problem(404, "No such dataset")} />);
    expect(screen.getByText("No such dataset")).toBeInTheDocument();
    rerender(<ApiState result={problem(422, "Name is required")} returnTo="/settings/org" />);
    expect(screen.getByText("Name is required")).toBeInTheDocument();
    expect(screen.getByRole("link")).toHaveAttribute("href", "/settings/org");
    rerender(<ApiState result={problem(503, "internal detail")} />);
    expect(screen.queryByText("internal detail")).not.toBeInTheDocument();
  });

  it("sends MFA and expired sessions to the right place", () => {
    render(<ApiState result={{ ok: false, status: 403, problem: { type: "https://dcs-pis.dev/problems/mfa-required", title: "MFA", status: 403 } }} returnTo="/settings/team" />);
    expect(redirect).toHaveBeenCalledWith("/auth/mfa?returnTo=%2Fsettings%2Fteam");
    render(<ApiState result={problem(401)} />);
    expect(redirect).toHaveBeenCalledWith("/session-expired");
  });
});

describe("shell", () => {
  it("org switcher shows the active org and role", () => {
    render(<OrgSwitcher memberships={[membership, other]} activeOrgId="org-1" />);
    const trigger = screen.getByRole("button", { name: "Switch organisation" });
    expect(trigger).toHaveTextContent("Northwind Fitness");
    expect(trigger).toHaveTextContent("Owner");
  });

  it("org switcher without an active org asks to select one", () => {
    render(<OrgSwitcher memberships={[membership]} activeOrgId="missing" />);
    expect(screen.getByRole("button", { name: "Switch organisation" })).toHaveTextContent("Select organisation");
  });

  it("top bar renders the switcher, bell and profile menu", () => {
    render(<Topbar me={me} membership={membership} unread={3} />);
    expect(screen.getByRole("button", { name: "Switch organisation" })).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Notifications (3 unread)" })).toHaveAttribute("href", "/notifications");
    expect(screen.getAllByRole("button").length).toBeGreaterThanOrEqual(2);
  });
});

class FakeSocket {
  static last: FakeSocket | undefined;
  sent: string[] = [];
  onopen: (() => void) | null = null;
  onmessage: ((m: { data: string }) => void) | null = null;
  onclose: (() => void) | null = null;
  constructor(public url: string) {
    FakeSocket.last = this;
  }
  send(data: string) {
    this.sent.push(data);
  }
  close() {
    /* closed by the hook on unmount */
  }
}

function socket(): FakeSocket {
  if (!FakeSocket.last) throw new Error("no WebSocket was opened");
  return FakeSocket.last;
}

describe("live events", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    refresh.mockClear();
    vi.stubGlobal("WebSocket", FakeSocket);
    vi.stubGlobal("fetch", vi.fn(async () => ({ ok: true, json: async () => ({ token: "jwt" }) })));
  });
  afterEach(() => {
    vi.useRealTimers();
    vi.unstubAllGlobals();
  });

  it("authenticates first, counts notifications and refreshes", async () => {
    render(<NotificationBell orgId="org-1" initialUnread={0} realtimeUrl="ws://rt.test/v1/events" />);
    await act(async () => {
      await vi.runOnlyPendingTimersAsync();
    });
    const ws = socket();
    act(() => ws.onopen?.());
    expect(JSON.parse(ws.sent[0] ?? "{}")).toEqual({ type: "auth", token: "jwt", org_id: "org-1" });
    act(() => ws.onmessage?.({ data: JSON.stringify({ type: "ping" }) }));
    act(() => ws.onmessage?.({ data: "pong" }));
    act(() => ws.onmessage?.({ data: JSON.stringify({ type: "notification.created" }) }));
    expect(screen.getByRole("link", { name: "Notifications (1 unread)" })).toBeInTheDocument();
    act(() => ws.onmessage?.({ data: JSON.stringify({ type: "tenant.provisioned" }) }));
    expect(refresh).toHaveBeenCalledTimes(2);
    act(() => ws.onclose?.());
    await act(async () => {
      await vi.advanceTimersByTimeAsync(1000);
    });
    expect(FakeSocket.last).not.toBe(ws); // reconnected with back-off
  });

  it("shows provisioning steps as they arrive and polls as a fallback", async () => {
    render(<ProvisioningSteps orgId="org-1" realtimeUrl="ws://rt.test/v1/events" />);
    await act(async () => {
      await vi.runOnlyPendingTimersAsync();
    });
    const ws = socket();
    act(() => ws.onmessage?.({ data: JSON.stringify({ type: "provisioning.step", action: "tenant.provision.key_created" }) }));
    act(() => ws.onmessage?.({ data: JSON.stringify({ type: "provisioning.step", action: "custom.step" }) }));
    expect(screen.getByText("✓ Encryption key created")).toBeInTheDocument();
    expect(screen.getByText("✓ custom.step")).toBeInTheDocument();
    await act(async () => {
      await vi.advanceTimersByTimeAsync(5000);
    });
    expect(refresh).toHaveBeenCalled();
  });

  it("does nothing without a realtime URL and retries when the token call fails", async () => {
    render(<NotificationBell orgId="org-1" initialUnread={120} />);
    expect(screen.getByText("99+")).toBeInTheDocument();
    vi.stubGlobal("fetch", vi.fn(async () => { throw new Error("offline"); }));
    FakeSocket.last = undefined;
    render(<NotificationBell orgId="org-2" initialUnread={0} realtimeUrl="ws://rt.test/v1/events" />);
    await act(async () => {
      await vi.runOnlyPendingTimersAsync();
    });
    expect(FakeSocket.last).toBeUndefined();
  });
});
