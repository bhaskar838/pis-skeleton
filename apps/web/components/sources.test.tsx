import type { Source } from "@dcs/api-client";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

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
    expect(pauseEffect("api")).toMatch(/No new data/);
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
