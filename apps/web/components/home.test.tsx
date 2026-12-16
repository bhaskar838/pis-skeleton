import type { FeedInsight } from "@dcs/api-client";
import { render, screen, within } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import { AttentionPanel, HealthStrip, InsightsPanel, ToolkitPanel } from "./home/home-panels";

const NOW = new Date("2026-12-16T12:00:00Z");

describe("H-01's panels (P3-T9d)", () => {
  it("draws each health figure as a link to where it comes from", () => {
    render(
      <HealthStrip
        label="Pipeline health"
        tiles={[
          { title: "Sources", value: "2 sources", detail: "1 needs attention", tone: "danger", href: "/sources" },
          { title: "Data quality", value: "Not scored yet", detail: "Scored once data quality rules run", tone: "neutral", href: "/studio/readiness" },
        ]}
      />,
    );
    const strip = screen.getByRole("list", { name: "Pipeline health" });
    const links = within(strip).getAllByRole("link");
    expect(links.map((l) => l.getAttribute("href"))).toEqual(["/sources", "/studio/readiness"]);
    expect(links[0]?.textContent).toContain("2 sources");
    expect(links[0]?.textContent).toContain("1 needs attention");
  });

  it("draws nothing when the person may read no figure", () => {
    const { container } = render(<HealthStrip label="Pipeline health" tiles={[]} />);
    expect(container.innerHTML).toBe("");
  });

  it("lists what needs attention, or says nothing does", () => {
    const { rerender } = render(<AttentionPanel title="Needs your attention" empty="Nothing needs your attention right now." tasks={[]} />);
    expect(screen.getByText("Nothing needs your attention right now.")).toBeTruthy();
    rerender(
      <AttentionPanel
        title="Needs your attention"
        empty="-"
        tasks={[{ text: "2 mapping reviews wait for a person", href: "/studio/reviews" }]}
      />,
    );
    expect(screen.getByRole("link", { name: "Open" }).getAttribute("href")).toBe("/studio/reviews");
  });

  it("sums up the toolkit with links to it", () => {
    render(<ToolkitPanel title="Toolkit" empty="-" lines={["1 tool running"]} />);
    expect(screen.getByText("1 tool running")).toBeTruthy();
    expect(screen.getByRole("link", { name: "My tools" }).getAttribute("href")).toBe("/toolkit/mine");
    expect(screen.getByRole("link", { name: "Recommendation" }).getAttribute("href")).toBe("/toolkit/recommendation");
  });

  it("lists the latest insights by their share links, their words as text", () => {
    const item = {
      id: "0193a5c2-d1e0-7c3b-9f2a-4d6e8b0c1f99",
      title: "<i>Members</i> at risk",
      tool_id: "ref.churn",
      importance: "high",
      created_at: "2026-12-16T09:00:00Z",
    } as FeedInsight;
    render(<InsightsPanel title="Latest insights" empty="-" items={[item]} now={NOW} />);
    const link = screen.getByRole("link", { name: "<i>Members</i> at risk" });
    expect(link.getAttribute("href")).toBe(`/insights/${item.id}`);
    expect(link.querySelector("i")).toBeNull();
    expect(screen.getByText(/3 hours ago/)).toBeTruthy();
    expect(screen.getByRole("link", { name: "All insights" }).getAttribute("href")).toBe("/insights");
  });
});
