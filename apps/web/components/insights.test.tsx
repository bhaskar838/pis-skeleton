import { render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import type { Insight } from "@/lib/insights";

// vega-embed draws into the DOM with a real browser's layout: a stand-in records what it was asked to draw.
const embed = vi.fn();
vi.mock("vega-embed", () => ({ default: embed }));
vi.mock("vega-interpreter", () => ({ expressionInterpreter: { marker: "interpreter" } }));

const { InsightView } = await import("./insights/insight-view");
const { Narrative, inApp } = await import("./insights/narrative");
const { VegaChart, REFUSING_LOADER } = await import("./insights/vega-chart");

const finalize = vi.fn();
beforeEach(() => {
  embed.mockReset();
  finalize.mockReset();
  embed.mockResolvedValue({ finalize });
});

const INSIGHT: Insight = {
  id: "revenue",
  title: "Revenue by month",
  summary: "₹9,000 over three months",
  importance: "high",
  blocks: [
    { type: "kpi", label: "Revenue", value: 900000, unit: "INR_minor", delta: { value: 0.12, period: "mom" } } as never,
    {
      type: "timeseries",
      title: "By month",
      unit: "INR_minor",
      interval: "month",
      series: [{ name: "Revenue", points: [{ t: "2026-10-01", v: 400000 }] }],
    } as never,
    { type: "narrative", markdown: "Revenue **grew**." } as never,
    { type: "segment_list", segments: [{ name: "Regulars", size: 42, share: 0.25 }] } as never,
    { type: "sparkline", points: [] } as never, // no renderer knows it
  ],
};

describe("T-05 insight renderer", () => {
  it("draws each block it knows and says which it does not", async () => {
    render(<InsightView insight={INSIGHT} locale={{}} />);
    expect(screen.getByRole("heading", { name: "Revenue by month" })).toBeInTheDocument();
    expect(screen.getByText("high")).toBeInTheDocument();
    expect(screen.getByText("₹9,000 over three months")).toBeInTheDocument();
    expect(screen.getByText("₹9,000.00")).toBeInTheDocument();
    expect(screen.getByText("+12%")).toBeInTheDocument();
    expect(screen.getByText("vs the month before")).toBeInTheDocument();
    expect(screen.getByText("₹4,000.00")).toBeInTheDocument(); // the timeseries' figures, also as a table
    expect(screen.getByText("grew").tagName).toBe("STRONG");
    expect(screen.getByText("Regulars")).toBeInTheDocument(); // every contract block type is drawn (P3-T8b1)
    expect(screen.getByText("This part of the insight (sparkline) cannot be shown.")).toBeInTheDocument();
    await waitFor(() => expect(embed).toHaveBeenCalledTimes(1));
    const [, spec, options] = embed.mock.calls[0] ?? [];
    expect(spec.data.values).toEqual([{ series: "Revenue", t: "2026-10-01", v: 4000 }]);
    expect(options).toMatchObject({ actions: false, renderer: "svg", ast: true, expr: { marker: "interpreter" } });
    expect(options.loader).toBe(REFUSING_LOADER);
  });

  it("keeps a tool's words as text: no HTML, no images, no links out of the app", () => {
    const { container } = render(
      <Narrative
        markdown={[
          "<script>alert(1)</script><b>bold</b>",
          "![x](https://evil.example/pixel.png)",
          "[away](https://evil.example) [script](javascript:alert(1)) [model](/studio/model) [proto](//evil.example)",
        ].join("\n\n")}
      />,
    );
    expect(container.querySelector("script, b, img, iframe")).toBeNull();
    expect(container.innerHTML).not.toContain("evil.example");
    expect(container.innerHTML).not.toContain("javascript:");
    const links = [...container.querySelectorAll("a")];
    expect(links.map((a) => a.getAttribute("href"))).toEqual(["/studio/model"]);
    expect(screen.getByText("away").tagName).toBe("SPAN");
    expect([inApp("/x"), inApp("//x"), inApp("https://x"), inApp("/\\x")]).toEqual([true, false, false, false]);
  });

  it("says when a chart cannot be drawn and lets go of one it drew", async () => {
    embed.mockRejectedValueOnce(new Error("bad spec"));
    const spec = { mark: "bar", data: { values: [] }, encoding: {} };
    render(<VegaChart spec={spec} label="Broken" />);
    expect(await screen.findByText("This chart cannot be drawn.")).toBeInTheDocument();
    const drawn = render(<VegaChart spec={spec} label="Orders" />);
    expect(screen.getByRole("img", { name: "Orders" })).toBeInTheDocument();
    await waitFor(() => expect(embed).toHaveBeenCalledTimes(2));
    drawn.unmount();
    await waitFor(() => expect(finalize).toHaveBeenCalled());
    await expect(REFUSING_LOADER.load()).rejects.toThrow("charts load nothing");
  });
});
