import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import type { BrowseResult } from "@/app/(app)/sources/actions";

import { DriveFiles } from "./sources/drive-files";

const SOURCE = "11111111-1111-4111-8111-111111111111";
const saved = (picks: unknown) =>
  Promise.resolve({ ok: true as const, source: { id: SOURCE } as never, picks });

function props(over: Partial<Parameters<typeof DriveFiles>[0]> = {}) {
  return {
    sourceId: SOURCE,
    label: "OneDrive or SharePoint",
    initial: [{ id: "01A", name: "stock.csv", drive_id: "b!d" }],
    canWrite: true,
    picker: vi.fn().mockResolvedValue({ ok: true, picker: { mode: "browse" } }),
    browse: vi.fn(),
    save: vi.fn((_: string, picks: unknown) => saved(picks)),
    ...over,
  };
}

describe("S-08's Files tab for a drive source (P4-T8b)", () => {
  it("lists folders through DCS, adds the files ticked and saves IDs and names only", async () => {
    const browse = vi.fn(async (_s: string, folder?: string): Promise<BrowseResult> =>
      folder
        ? {
            ok: true,
            listing: {
              entries: [{ id: "01B", name: "budget.xlsx", folder: false, size: 4096, drive_id: "b!f" }],
              more: false,
              reason: null,
            },
          }
        : {
            ok: true,
            listing: {
              entries: [{ id: "root", name: "Finance", folder: true, drive_id: "b!f" }],
              more: true,
              reason: null,
            },
          },
    );
    const p = props({ browse });
    render(<DriveFiles {...p} />);
    fireEvent.click(screen.getByRole("button", { name: "Choose files" }));
    const finance = await screen.findByRole("button", { name: /Finance/ });
    expect(screen.getByText("This folder holds more than DCS lists; open a subfolder.")).toBeInTheDocument();
    fireEvent.click(finance);
    await waitFor(() => expect(browse).toHaveBeenLastCalledWith(SOURCE, "root", "b!f"));
    fireEvent.click(await screen.findByRole("checkbox", { name: /budget.xlsx/ }));
    expect(screen.getByText("4 KB")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Add 1 file" }));
    await waitFor(() =>
      expect(p.save).toHaveBeenCalledWith(SOURCE, [
        { id: "01A", name: "stock.csv", drive_id: "b!d" },
        { id: "01B", name: "budget.xlsx", drive_id: "b!f" },
      ]),
    );
    expect(await screen.findByText("Saved. The next sync reads the files you picked.")).toBeInTheDocument();
    expect(within(screen.getByRole("list", { name: "Picked files" })).getAllByRole("listitem")).toHaveLength(
      2,
    );
  });

  it("says when the drive refused the listing", async () => {
    const browse = vi
      .fn()
      .mockResolvedValue({ ok: true, listing: { entries: [], more: false, reason: "unauthorized" } });
    render(<DriveFiles {...props({ browse })} />);
    fireEvent.click(screen.getByRole("button", { name: "Choose files" }));
    expect(
      await screen.findByText("OneDrive or SharePoint did not list this folder (unauthorized)."),
    ).toBeInTheDocument();
  });

  it("removes a file but never the last one, and gives a viewer no controls", async () => {
    const p = props({
      initial: [
        { id: "a", name: "a.csv" },
        { id: "b", name: "b.csv" },
      ],
    });
    const { unmount } = render(<DriveFiles {...p} />);
    fireEvent.click(screen.getByRole("button", { name: "Stop reading a.csv" }));
    await waitFor(() => expect(p.save).toHaveBeenCalledWith(SOURCE, [{ id: "b", name: "b.csv" }]));
    await waitFor(() => expect(screen.getByRole("button", { name: "Stop reading b.csv" })).toBeDisabled());
    unmount();
    render(<DriveFiles {...props({ canWrite: false })} />);
    expect(screen.queryByRole("button")).toBeNull();
  });

  it("picks in Google's picker and keeps only what it answered", async () => {
    const google = vi.fn().mockResolvedValue([{ id: "1Xy", name: "orders.csv" }]);
    const picker = vi.fn().mockResolvedValue({
      ok: true,
      picker: {
        mode: "google",
        client_id: "c",
        api_key: "k",
        app_id: "1",
        scope: "https://www.googleapis.com/auth/drive.file",
      },
    });
    const p = props({ label: "Google Drive", initial: [], picker, google });
    render(<DriveFiles {...p} />);
    expect(screen.getByText("No files picked yet")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Choose files" }));
    await waitFor(() =>
      expect(google).toHaveBeenCalledWith({
        client_id: "c",
        api_key: "k",
        app_id: "1",
        scope: "https://www.googleapis.com/auth/drive.file",
      }),
    );
    await waitFor(() =>
      expect(p.save).toHaveBeenCalledWith(SOURCE, [{ id: "1Xy", name: "orders.csv", drive_id: null }]),
    );
  });

  it("shows why Google's picker did not open and what the API refused", async () => {
    const google = vi.fn().mockRejectedValue(new Error("The Google sign-in was closed."));
    const picker = vi.fn().mockResolvedValue({
      ok: true,
      picker: { mode: "google", client_id: "c", api_key: "k", app_id: "1", scope: "s" },
    });
    const { unmount } = render(<DriveFiles {...props({ picker, google })} />);
    fireEvent.click(screen.getByRole("button", { name: "Choose files" }));
    expect(await screen.findByText("The Google sign-in was closed.")).toBeInTheDocument();
    unmount();
    const refused = vi.fn().mockResolvedValue({
      ok: false,
      error: "Picking files from this drive is not set up on this deployment yet.",
    });
    render(<DriveFiles {...props({ picker: refused })} />);
    fireEvent.click(screen.getByRole("button", { name: "Choose files" }));
    expect(
      await screen.findByText("Picking files from this drive is not set up on this deployment yet."),
    ).toBeInTheDocument();
  });

  it("takes the simulator's picks from its own origin and this request's channel only", async () => {
    const open = vi.spyOn(window, "open").mockReturnValue(null);
    const picker = vi.fn().mockResolvedValue({
      ok: true,
      picker: { mode: "simulator", url: "http://localhost:8090/picker/google_drive" },
    });
    const p = props({ initial: [], picker });
    render(<DriveFiles {...p} />);
    fireEvent.click(screen.getByRole("button", { name: "Choose files" }));
    await waitFor(() => expect(open).toHaveBeenCalled());
    const opened = new URL(String(open.mock.calls[0]?.[0]));
    const channel = opened.searchParams.get("channel");
    expect(opened.searchParams.get("origin")).toBe(window.location.origin);
    act(() => {
      window.dispatchEvent(
        new MessageEvent("message", {
          origin: "http://evil.test",
          data: { channel, picks: [{ id: "x", name: "x" }] },
        }),
      );
    });
    expect(p.save).not.toHaveBeenCalled();
    act(() => {
      window.dispatchEvent(
        new MessageEvent("message", {
          origin: "http://localhost:8090",
          data: { channel, picks: [{ id: "a", name: "a.csv" }] },
        }),
      );
    });
    await waitFor(() =>
      expect(p.save).toHaveBeenCalledWith(SOURCE, [{ id: "a", name: "a.csv", drive_id: null }]),
    );
    open.mockRestore();
  });
});
