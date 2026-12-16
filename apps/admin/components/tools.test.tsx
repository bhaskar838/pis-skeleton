import type { Schemas } from "@dcs/api-client";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import { reportOf } from "@/lib/tools";

import { ImportForm, RetireToolForm, VersionActions } from "./tool-forms";
import { ContractReportView, ImageFacts, ManifestView, ReportBadge, Thresholds, ToolTable, VersionTable } from "./tools";

/** The table row at `i`, header first. */
function row(i: number): HTMLElement {
  const r = screen.getAllByRole("row")[i];
  if (!r) throw new Error(`no row ${i}`);
  return r;
}

const done = (name: string) =>
  vi.fn(async (_: unknown, form: FormData) => ({ ok: true, message: `${name} ${[...form.entries()].map(([k, v]) => `${k}=${String(v)}`).join(" ")}` }));
const importToolVersion = done("imported");
const changeToolVersion = done("changed");
const retireToolForGood = done("retired");
vi.mock("@/app/actions", () => ({
  importToolVersion: (s: unknown, f: FormData) => importToolVersion(s, f),
  changeToolVersion: (s: unknown, f: FormData) => changeToolVersion(s, f),
  retireToolForGood: (s: unknown, f: FormData) => retireToolForGood(s, f),
}));

const TOOL: Schemas["ToolRow"] = {
  id: "ref.revenue_by_month",
  name: "Revenue by Month",
  category: "finance.revenue",
  kind: "analysis",
  status: "active",
  latest_version: "0.1.0",
  newest_version: "0.2.0",
  version_count: 2,
  created_at: "2026-12-10T09:00:00Z",
  updated_at: null,
};

const VERSION: Schemas["VersionRow"] = {
  id: "0193b4c2-7a1e-7c3d-8e9f-0a1b2c3d4e5f",
  version: "0.2.0",
  status: "imported",
  repository: "tools/ref.revenue_by_month",
  image_digest: `sha256:${"ab".repeat(32)}`,
  eri_version: "1.0",
  imported_by: "ops@dcs.example",
  imported_at: "2026-12-16T09:00:00Z",
  published_at: null,
  retired_at: null,
};

const REPORT = {
  suite_version: "1.0",
  eri_version: "1.0",
  tool: { id: TOOL.id, version: "0.2.0" },
  passed: false,
  cases: [
    { case: "manifest", passed: true, outcome: "checked", errors: [], notes: [], seconds: null },
    { case: "tenant_a", passed: false, outcome: "failed", errors: ["exit 1 without a result"], notes: ["<b>boom</b> at x.py:3"], seconds: 2.5 },
  ],
};

describe("M-09 registry views", () => {
  it("lists tools with their status and published release", () => {
    render(<ToolTable tools={[TOOL, { ...TOOL, id: "ref.gone", name: "Gone", status: "retired", latest_version: null, kind: null }]} />);
    expect(within(row(1)).getByRole("link", { name: "Revenue by Month" })).toHaveAttribute("href", "/tools/ref.revenue_by_month");
    expect(row(1)).toHaveTextContent("finance.revenue · analysis");
    expect(row(2)).toHaveTextContent("Retired");
    expect(row(2)).toHaveTextContent("none");
    render(<ToolTable tools={[]} />);
    expect(screen.getByText("No tools yet")).toBeInTheDocument();
  });

  it("lists a tool's versions linked to their pages", () => {
    render(<VersionTable toolId={TOOL.id} versions={[VERSION, { ...VERSION, id: "x", version: "0.1.0", status: "published", published_at: "2026-12-15T09:00:00Z" }]} />);
    expect(screen.getByRole("link", { name: "0.2.0" })).toHaveAttribute("href", "/tools/ref.revenue_by_month/0.2.0");
    const [imported, published] = [row(1), row(2)];
    expect(imported).toHaveTextContent("Imported");
    expect(imported).toHaveTextContent("no");
    expect(published).toHaveTextContent("Published");
    expect(within(published).getAllByRole("cell")[3]).toHaveAttribute("title", "2026-12-15T09:00:00Z");
    expect(screen.getAllByText(/^sha256:abababab/)).toHaveLength(2);
  });

  it("shows a report case by case, a tool's words as text", () => {
    const { container } = render(<ContractReportView report={reportOf(REPORT)} />);
    expect(screen.getByText("Suite 1.0 · ERI 1.0")).toBeInTheDocument();
    const failed = row(2);
    expect(failed).toHaveTextContent("Northwind Fitness (tenant_a)");
    expect(failed).toHaveTextContent("Failed");
    expect(failed).toHaveTextContent("exit 1 without a result");
    expect(within(failed).getByText("<b>boom</b> at x.py:3")).toBeInTheDocument(); // never markup
    expect(container.querySelector("b")).toBeNull();
    render(<ContractReportView report={null} />);
    expect(screen.getByText("No report yet")).toBeInTheDocument();
    render(<ReportBadge contractTest={REPORT} />);
    expect(screen.getAllByText("Failed").length).toBeGreaterThanOrEqual(2);
  });

  it("shows the image and the manifest as text", () => {
    render(<ImageFacts image={{ platform: "linux/amd64", env_names: ["DCS_TOOL_MODULE"], signed_by: "sha256:key" }} digest={VERSION.image_digest} repository={VERSION.repository} />);
    expect(screen.getByText("tools/ref.revenue_by_month")).toBeInTheDocument();
    expect(screen.getByText("DCS_TOOL_MODULE")).toBeInTheDocument();
    expect(screen.getByText("sha256:key")).toBeInTheDocument();
    render(<ManifestView manifest={{ id: TOOL.id, description: "<script>x</script>" }} />);
    expect(screen.getByText(/"description": "<script>x<\/script>"/)).toBeInTheDocument();
  });

  it("shows the thresholds as percentages", () => {
    const settings = [{ key: "engine_bay.relevant_percent", label: "Relevance a tool needs to be offered (%)", value: 35 }] as unknown as Schemas["SettingOut"][];
    render(<Thresholds settings={settings} />);
    expect(screen.getByText("35%")).toBeInTheDocument();
  });
});

describe("M-09 forms", () => {
  it("imports by repository and digest", async () => {
    render(<ImportForm />);
    fireEvent.change(screen.getByLabelText("Repository"), { target: { value: "tools/ref.echo" } });
    fireEvent.change(screen.getByLabelText("Digest"), { target: { value: `sha256:${"0".repeat(64)}` } });
    fireEvent.click(screen.getByRole("button", { name: "Import" }));
    await waitFor(() => expect(screen.getByRole("status")).toHaveTextContent(`imported repository=tools/ref.echo digest=sha256:${"0".repeat(64)}`));
  });

  it("offers each action its own form, retiring only when ticked", async () => {
    render(<VersionActions toolId={TOOL.id} version="0.2.0" actions={["publish", "test", "retire"]} />);
    expect(screen.getByRole("button", { name: "Publish" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Test again" })).toBeInTheDocument();
    expect(screen.getByRole("checkbox", { name: "Retire 0.2.0 for good" })).toBeRequired();
    fireEvent.click(screen.getByRole("button", { name: "Publish" }));
    await waitFor(() => expect(screen.getByRole("status")).toHaveTextContent("changed tool_id=ref.revenue_by_month version=0.2.0 action=publish"));
    fireEvent.click(screen.getByRole("checkbox", { name: "Retire 0.2.0 for good" }));
    fireEvent.click(screen.getByRole("button", { name: "Retire" }));
    await waitFor(() => expect(changeToolVersion.mock.calls.at(-1)?.[1].get("confirm")).toBe("yes"));
    expect(changeToolVersion.mock.calls.at(-1)?.[1].get("action")).toBe("retire");
  });

  it("offers nothing when there is nothing to do", () => {
    const { container } = render(<VersionActions toolId={TOOL.id} version="0.2.0" actions={[]} />);
    expect(container).toBeEmptyDOMElement();
  });

  it("retires a tool once its ID is typed", async () => {
    render(<RetireToolForm toolId={TOOL.id} />);
    fireEvent.change(screen.getByLabelText("Type the tool's ID to confirm"), { target: { value: TOOL.id } });
    fireEvent.click(screen.getByRole("button", { name: "Retire the tool" }));
    await waitFor(() => expect(screen.getByRole("status")).toHaveTextContent(`retired tool_id=${TOOL.id} confirm=${TOOL.id}`));
  });
});
