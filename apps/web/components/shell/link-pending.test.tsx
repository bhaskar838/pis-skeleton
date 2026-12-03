import { render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

const status = vi.hoisted(() => ({ pending: false }));
vi.mock("next/link", () => ({ useLinkStatus: () => status }));
const { LinkPending } = await import("./link-pending");

describe("LinkPending", () => {
  it("announces loading only while its navigation is in flight", () => {
    const { rerender } = render(<LinkPending />);
    expect(screen.getByRole("status")).toHaveTextContent("");
    status.pending = true;
    rerender(<LinkPending />);
    expect(screen.getByRole("status")).toHaveTextContent("Loading page…");
  });
});
