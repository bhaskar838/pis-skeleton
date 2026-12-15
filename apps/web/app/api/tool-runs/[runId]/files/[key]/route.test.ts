import { afterEach, describe, expect, it, vi } from "vitest";

const upstream = vi.fn();
vi.mock("@/lib/api", () => ({ upstream }));

const { GET } = await import("./route");

const RUN = "run_" + "a".repeat(32);

function get(runId = RUN, key = "main", headers: Record<string, string> = {}) {
  return GET(new Request(`https://app.test/api/tool-runs/${runId}/files/${key}`, { headers }), {
    params: Promise.resolve({ runId, key }),
  });
}

afterEach(() => upstream.mockReset());

describe("a tool run's file download (ADR-0102)", () => {
  it("streams data-api's file as an attachment that is never cached or sniffed", async () => {
    upstream.mockResolvedValue(
      new Response("month,revenue\n", {
        headers: {
          "content-type": "text/html",
          "content-disposition": 'attachment; filename="revenue.csv"',
          "content-length": "14",
        },
      }),
    );
    const resp = await get(RUN, "main", { "sec-fetch-site": "same-origin" });
    expect(upstream).toHaveBeenCalledWith(`/v1/results/runs/${RUN}/artifacts/main`, { service: "data" });
    expect(resp.status).toBe(200);
    expect(await resp.text()).toBe("month,revenue\n");
    expect(resp.headers.get("content-type")).toBe("application/octet-stream");
    expect(resp.headers.get("content-disposition")).toBe('attachment; filename="revenue.csv"');
    expect(resp.headers.get("content-length")).toBe("14");
    expect(resp.headers.get("cache-control")).toBe("private, no-store");
    expect(resp.headers.get("x-content-type-options")).toBe("nosniff");
  });

  it("answers an attachment even when data-api's answer says otherwise", async () => {
    upstream.mockResolvedValue(new Response("x", { headers: { "content-disposition": "inline" } }));
    expect((await get()).headers.get("content-disposition")).toBe("attachment");
  });

  it("refuses a link from another site and IDs data-api would not take, without asking it", async () => {
    expect((await get(RUN, "main", { "sec-fetch-site": "cross-site" })).status).toBe(403);
    expect((await get("run_1")).status).toBe(400);
    expect((await get(RUN, "..")).status).toBe(400);
    expect(upstream).not.toHaveBeenCalled();
  });

  it("says in words why a file cannot be downloaded", async () => {
    upstream.mockResolvedValueOnce(null);
    const down = await get();
    expect(down.status).toBe(503);
    expect(await down.text()).toMatch(/can't be downloaded right now/);
    upstream.mockResolvedValueOnce(new Response('{"title":"Not found"}', { status: 404 }));
    const missing = await get();
    expect([missing.status, await missing.text()]).toEqual([404, "This file is not available."]);
    upstream.mockResolvedValueOnce(new Response(null, { status: 403 }));
    expect((await get()).status).toBe(403);
    upstream.mockResolvedValueOnce(new Response("boom", { status: 500 }));
    const failed = await get();
    expect(failed.status).toBe(502);
    expect(failed.headers.get("content-type")).toMatch(/^text\/plain/);
  });
});
