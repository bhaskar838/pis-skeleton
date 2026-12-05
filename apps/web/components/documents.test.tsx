import type { DocumentChunk } from "@dcs/api-client";
import { render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import { visibleNav } from "@/lib/nav";

vi.mock("next/navigation", () => ({ usePathname: () => "/studio/documents", useRouter: () => ({ refresh: vi.fn() }) }));

const { Snippet } = await import("./documents/snippet");
const { DocumentText } = await import("./documents/document-text");
const { Sidebar } = await import("./shell/sidebar");

function chunk(ordinal: number, page: number | null, kind: string, text: string, level: number | null = null): DocumentChunk {
  return { ordinal, block: ordinal, part: 1, page, kind, level, text, locator: null };
}

describe("documents", () => {
  it("highlights matched words without reading markup", () => {
    const { container } = render(<Snippet text={"Late \u0002invoices\u0003 carry <b>interest</b>"} />);
    expect(screen.getByText("invoices").tagName).toBe("MARK");
    expect(container.querySelector("b")).toBeNull();
    expect(container).toHaveTextContent("Late invoices carry <b>interest</b>");
  });

  it("shows the text by kind, marks each new page and anchors every chunk", () => {
    const { container } = render(
      <DocumentText
        unit="page"
        chunks={[
          chunk(1, 1, "title", "Quarterly report"),
          chunk(2, 1, "section_header", "Sales", 1),
          chunk(3, 1, "text", "Sales grew."),
          chunk(4, 2, "list_item", "Invoices are due."),
          chunk(5, 2, "section_header", "Detail", 2),
          chunk(6, 2, "caption", "Figure 1"),
          chunk(7, 2, "code", "x = 1"),
        ]}
      />,
    );
    expect(screen.getByRole("heading", { name: "Quarterly report", level: 3 })).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "Sales", level: 4 })).toHaveClass("text-lg");
    expect(screen.getByRole("heading", { name: "Detail", level: 4 })).toHaveClass("text-base");
    expect(screen.getAllByText(/^Page \d$/).map((e) => e.textContent)).toEqual(["Page 1", "Page 2"]);
    expect(container.querySelector("#c-4")).toHaveTextContent("Page 2Invoices are due.");
    expect(screen.getByText("x = 1").tagName).toBe("PRE");
    expect(screen.getByText("Figure 1")).toHaveClass("text-muted-foreground");
  });

  it("marks no pages in flowing documents", () => {
    render(<DocumentText unit={null} chunks={[chunk(1, null, "text", "Intro"), chunk(2, null, "text", "More")]} />);
    expect(screen.queryByText(/^Page/)).not.toBeInTheDocument();
    expect(screen.getByText("More")).toBeInTheDocument();
  });

  it("opens Data Studio's pages in the sidebar and marks Documents", () => {
    render(<Sidebar items={visibleNav(["org:read", "studio:read"])} />);
    expect(screen.getByRole("link", { name: "Datasets" })).toHaveAttribute("href", "/studio/datasets");
    expect(screen.getByRole("link", { name: "Documents" })).toHaveAttribute("aria-current", "page");
  });
});
