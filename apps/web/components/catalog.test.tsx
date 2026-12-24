import type { CatalogEntrySummary } from "@dcs/api-client";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import { CatalogView } from "./sources/catalog-view";
import { RequestConnector } from "./sources/request-connector";

function entry(extra: Partial<CatalogEntrySummary> = {}): CatalogEntrySummary {
  return {
    id: "zoho_books",
    display_name: "Zoho Books",
    categories: ["accounting"],
    deployment: "cloud",
    coverage: "FULL",
    connector: "zoho_books",
    database: null,
    bridge: null,
    verified: true,
    ...extra,
  };
}

describe("S-02, the connector catalog (P4-T9c)", () => {
  it("shows each system with its coverage and what DCS offers for it", () => {
    render(
      <CatalogView
        filter={{ q: null, category: null }}
        entries={[
          entry(),
          entry({
            id: "tally_prime",
            display_name: "Tally Prime",
            deployment: "desktop",
            coverage: "EXPORT_ONLY",
            connector: null,
            verified: false,
          }),
          entry({
            id: "postgres",
            display_name: "PostgreSQL",
            categories: ["database"],
            deployment: "hybrid",
            coverage: "NONE",
            connector: null,
            database: "postgres",
          }),
        ]}
        request={vi.fn()}
      />,
    );
    expect(screen.getByText("3 systems.")).toBeInTheDocument();
    const postgres = screen.getByRole("article", { name: "PostgreSQL" });
    expect(postgres).toHaveTextContent("DCS connector");
    expect(within(postgres).getByRole("link", { name: "Connect the database" })).toHaveAttribute(
      "href",
      "/sources/new/database/postgres",
    );
    const zoho = screen.getByRole("article", { name: "Zoho Books" });
    expect(zoho).toHaveTextContent("Accounting");
    expect(zoho).toHaveTextContent("Full API");
    expect(zoho).toHaveTextContent("DCS connector");
    expect(within(zoho).getByRole("link", { name: "Connect" })).toHaveAttribute(
      "href",
      "/sources/new/api/zoho_books",
    );
    const tally = screen.getByRole("article", { name: "Tally Prime" });
    expect(tally).toHaveTextContent("Exports only");
    expect(tally).toHaveTextContent("Not yet verified");
    expect(tally).not.toHaveTextContent("DCS Bridge");
    expect(within(tally).getByRole("link", { name: "Upload its exports" })).toHaveAttribute(
      "href",
      "/sources/upload",
    );
    expect(screen.queryByRole("link", { name: "Clear" })).toBeNull();
  });

  it("keeps the search in a GET form and offers to request what it did not find", () => {
    render(<CatalogView filter={{ q: "dukaan", category: "ecommerce" }} entries={[]} request={vi.fn()} />);
    const form = screen.getByRole("search", { name: "Search the catalog" });
    expect(form).toHaveAttribute("method", "get");
    expect(screen.getByLabelText("System")).toHaveValue("dukaan");
    expect(screen.getByLabelText("Category")).toHaveValue("ecommerce");
    expect(screen.getByRole("link", { name: "Clear" })).toHaveAttribute("href", "/sources/catalog");
    expect(screen.getByText("No system matches")).toBeInTheDocument();
    expect(screen.getByLabelText("The system you use")).toHaveValue("dukaan");
  });

  it("says when the list is cut at the limit", () => {
    const many = Array.from({ length: 100 }, (_, i) => entry({ id: `s${i}`, display_name: `System ${i}` }));
    render(<CatalogView filter={{ q: null, category: null }} entries={many} request={vi.fn()} />);
    expect(screen.getByText("The first 100 systems; narrow the search to see others.")).toBeInTheDocument();
  });

  it("sends a request's name, then clears it", async () => {
    const request = vi.fn().mockResolvedValue({ ok: true });
    render(<RequestConnector initial="  Dukaan " request={request} />);
    fireEvent.click(screen.getByRole("button", { name: "Request a connector" }));
    await waitFor(() => expect(request).toHaveBeenCalledWith("Dukaan"));
    expect(await screen.findByText(/The DCS team will look at it/)).toBeInTheDocument();
    expect(screen.getByLabelText("The system you use")).toHaveValue("");
  });

  it("refuses an empty name without asking, and shows the API's refusal", async () => {
    const request = vi.fn().mockResolvedValue({ ok: false, error: "You lack permission." });
    render(<RequestConnector request={request} />);
    fireEvent.click(screen.getByRole("button", { name: "Request a connector" }));
    expect(await screen.findByText("Name the system you use.")).toBeInTheDocument();
    expect(request).not.toHaveBeenCalled();
    fireEvent.change(screen.getByLabelText("The system you use"), { target: { value: "Dukaan" } });
    fireEvent.click(screen.getByRole("button", { name: "Request a connector" }));
    expect(await screen.findByText("You lack permission.")).toBeInTheDocument();
    expect(screen.getByLabelText("The system you use")).toHaveValue("Dukaan");
  });
});
