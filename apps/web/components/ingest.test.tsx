import type { Upload } from "@dcs/api-client";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const refresh = vi.fn();
vi.mock("next/navigation", () => ({ useRouter: () => ({ refresh }), usePathname: () => "/sources/upload" }));

interface FakeTusUpload {
  file: File;
  options: {
    endpoint: string;
    metadata: Record<string, string>;
    storeFingerprintForResuming: boolean;
    onProgress: (sent: number, total: number) => void;
    onSuccess: () => void;
    onError: (e: Error) => void;
  };
  start: ReturnType<typeof vi.fn>;
  abort: ReturnType<typeof vi.fn>;
}

const tus = vi.hoisted(() => {
  const instances: FakeTusUpload[] = [];
  class Upload {
    start = vi.fn();
    abort = vi.fn(async () => undefined);
    constructor(
      public file: File,
      public options: FakeTusUpload["options"],
    ) {
      instances.push(this as unknown as FakeTusUpload);
    }
  }
  return { instances, Upload };
});
vi.mock("tus-js-client", () => ({ Upload: tus.Upload }));

const { UploadCentre, effectiveStatus } = await import("./ingest/upload-centre");

function upload(id: string, status: Upload["status"], extra: Partial<Upload> = {}): Upload {
  return {
    id,
    status,
    filename: `${id}.csv`,
    size: 2048,
    declared_size: 2048,
    channel: "upload",
    content_type: "text/csv",
    created_at: new Date().toISOString(),
    duplicate_of: null,
    error: null,
    sha256: null,
    source_id: "s1",
    sync_run_id: null,
    updated_at: null,
    ...extra,
  };
}

class FakeSocket {
  static last: FakeSocket | undefined;
  onopen: (() => void) | null = null;
  onmessage: ((m: { data: string }) => void) | null = null;
  onclose: (() => void) | null = null;
  constructor(public url: string) {
    FakeSocket.last = this;
  }
  send() {}
  close() {}
}

function emit(event: Record<string, unknown>) {
  act(() => FakeSocket.last?.onmessage?.({ data: JSON.stringify(event) }));
}

const ticket = (id: string) => ({ ok: true as const, upload: upload(id, "ticketed"), ticket: "tkt-1", tusUrl: "http://tus.test/v1/tus/", maxBytes: 1 << 30 });

function setup(props: Partial<Parameters<typeof UploadCentre>[0]> = {}) {
  const start = vi.fn(async (_: { filename: string; size: number; contentType?: string }) => ticket("u-new"));
  const reingest = vi.fn(async (_: string) => ({ ok: true as const }));
  render(<UploadCentre orgId="org-1" uploads={[]} canWrite canViewDatasets start={start} reingest={reingest} {...props} />);
  return { start, reingest };
}

function only<T>(items: T[]): T {
  if (items.length !== 1 || items[0] === undefined) throw new Error(`expected one item, got ${items.length}`);
  return items[0];
}

function choose(...files: File[]) {
  fireEvent.change(screen.getByLabelText("Choose files to upload"), { target: { files } });
}

beforeEach(() => {
  refresh.mockClear();
  tus.instances.length = 0;
  FakeSocket.last = undefined;
});
afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

describe("effectiveStatus", () => {
  it("prefers a final server state, then live events, then the local transfer", () => {
    const quarantined = upload("a", "quarantined", { error: { code: "MALWARE_DETECTED" } });
    expect(effectiveStatus(quarantined, { status: "ingesting" })).toEqual({ status: "quarantined", reason: "MALWARE_DETECTED" });
    expect(effectiveStatus(upload("b", "uploaded"), { status: "ingesting", step: "scan" })).toEqual({ status: "ingesting", step: "scan" });
    expect(effectiveStatus(upload("c", "ticketed"), undefined, { sent: 1, size: 2, state: "sending" }).status).toBe("uploading");
    expect(effectiveStatus(upload("d", "uploading"), undefined, { sent: 2, size: 2, state: "sent" }).status).toBe("uploaded");
    expect(effectiveStatus(upload("e", "ingesting")).status).toBe("ingesting");
  });
});

describe("upload centre", () => {
  it("lists uploads with their state and the reason a file stopped", () => {
    setup({
      uploads: [
        upload("ok", "ingested"),
        upload("bad", "quarantined", { error: { code: "UNKNOWN_ENCODING" } }),
        upload("wide", "failed", { error: { code: "TOO_MANY_COLUMNS" } }),
      ],
      olderHref: "/sources/upload?cursor=x",
    });
    const table = screen.getByRole("table", { name: "Uploads" });
    expect(within(table).getByText("ok.csv")).toBeInTheDocument();
    expect(within(table).getByText("Ready")).toBeInTheDocument();
    expect(within(table).getByText("Text encoding not recognised.")).toBeInTheDocument();
    expect(within(table).getByText("Too many columns.")).toBeInTheDocument();
    expect(within(table).getAllByText("2.0 KB")).toHaveLength(3);
    expect(screen.getByRole("link", { name: "View datasets" })).toHaveAttribute("href", "/studio/datasets");
    expect(screen.getByRole("link", { name: "Older" })).toHaveAttribute("href", "/sources/upload?cursor=x");
  });

  it("marks files that arrived by e-mail", () => {
    setup({ uploads: [upload("mailed", "ingested", { channel: "email", filename: "March invoice.eml" }), upload("dropped", "ingested")] });
    const table = screen.getByRole("table", { name: "Uploads" });
    expect(within(table).getAllByText("Sent by e-mail")).toHaveLength(1);
    expect(within(table).getByText("March invoice.eml")).toBeInTheDocument();
  });

  it("shows an empty state, and a notice instead of the drop zone for read-only roles", () => {
    setup({ canWrite: false, canViewDatasets: false });
    expect(screen.getByText("No files yet")).toBeInTheDocument();
    expect(screen.getByText(/Your role can see uploads but not add files/)).toBeInTheDocument();
    expect(screen.queryByTestId("dropzone")).not.toBeInTheDocument();
  });

  it("gets a ticket, sends the file with tus and shows progress until it is received", async () => {
    const { start } = setup();
    choose(new File(["a,b\n1,2\n"], "sales.csv", { type: "text/csv" }));
    await waitFor(() => expect(tus.instances).toHaveLength(1));
    expect(start).toHaveBeenCalledWith({ filename: "sales.csv", size: 8, contentType: "text/csv" });
    const sent = only(tus.instances);
    expect(sent.options.endpoint).toBe("http://tus.test/v1/tus/");
    expect(sent.options.metadata).toEqual({ ticket: "tkt-1" }); // only the ticket: the hook sets the rest
    expect(sent.options.storeFingerprintForResuming).toBe(false);
    expect(sent.start).toHaveBeenCalledTimes(1);
    expect(screen.getByText("Uploading")).toBeInTheDocument();
    act(() => sent.options.onProgress(4, 8));
    expect(screen.getByText("50%")).toBeInTheDocument();
    act(() => sent.options.onSuccess());
    expect(screen.getByText("Received")).toBeInTheDocument();
    expect(refresh).toHaveBeenCalled();
  });

  it("resumes an interrupted transfer and cancels one", async () => {
    setup();
    const zone = screen.getByTestId("dropzone");
    fireEvent.dragOver(zone);
    fireEvent.drop(zone, { dataTransfer: { files: [new File(["x"], "a.csv")] } });
    await waitFor(() => expect(tus.instances).toHaveLength(1));
    const sent = only(tus.instances);
    act(() => sent.options.onError(new Error("network")));
    expect(screen.getByText(/Interrupted/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Resume" }));
    expect(sent.start).toHaveBeenCalledTimes(2);
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(sent.abort).toHaveBeenCalledWith(true));
    expect(screen.queryByRole("button", { name: "Cancel" })).not.toBeInTheDocument();
  });

  it("refuses empty files and shows why a ticket was refused", async () => {
    const start = vi.fn(async () => ({ ok: false as const, error: "The file is larger than your plan allows." }));
    setup({ start });
    choose(new File([], "empty.csv"), new File(["data"], "big.csv"));
    expect(await screen.findByText("big.csv: The file is larger than your plan allows.")).toBeInTheDocument();
    expect(screen.getByText("empty.csv: File is empty.")).toBeInTheDocument();
    expect(start).toHaveBeenCalledTimes(1);
    expect(tus.instances).toHaveLength(0);
  });

  it("follows live ingest steps and refreshes when a file is done", async () => {
    vi.stubGlobal("WebSocket", FakeSocket);
    vi.stubGlobal("fetch", vi.fn(async () => ({ ok: true, json: async () => ({ token: "jwt" }) })));
    setup({ uploads: [upload("u1", "uploaded")], realtimeUrl: "ws://rt.test/v1/events" });
    await waitFor(() => expect(FakeSocket.last).toBeDefined());
    emit({ type: "ingest.status", upload_id: "u1", status: "ingesting", step: "scan", reason: null });
    expect(screen.getByText("Checking for viruses…")).toBeInTheDocument();
    emit({ type: "ingest.status", upload_id: "u1" }); // malformed: ignored
    emit({ type: "notification.created" });
    expect(refresh).not.toHaveBeenCalled();
    emit({ type: "ingest.status", upload_id: "u1", status: "quarantined", step: "sniff", reason: "ENCRYPTED_FILE" });
    expect(screen.getByText("Password-protected file.")).toBeInTheDocument();
    expect(refresh).toHaveBeenCalledTimes(1);
  });

  it("polls while files are being processed", async () => {
    vi.useFakeTimers();
    setup({ uploads: [upload("u1", "ingesting")] });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(5000);
    });
    expect(refresh).toHaveBeenCalled();
  });

  it("processes a duplicate anyway on request", async () => {
    const reingest = vi.fn(async () => ({ ok: false as const, error: "Only once." }));
    setup({ uploads: [upload("dup", "duplicate", { duplicate_of: "orig" })], reingest });
    expect(screen.getByText(/Same content as a file received earlier/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Process anyway" }));
    expect(await screen.findByText("Only once.")).toBeInTheDocument();
    reingest.mockResolvedValueOnce({ ok: true } as never);
    fireEvent.click(screen.getByRole("button", { name: "Process anyway" }));
    await waitFor(() => expect(refresh).toHaveBeenCalled());
    expect(reingest).toHaveBeenLastCalledWith("dup");
  });
});
