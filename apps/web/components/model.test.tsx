import type { CoreColumn } from "@dcs/api-client";
import { fireEvent, render, screen } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

const push = vi.fn();
vi.mock("next/navigation", () => ({ useRouter: () => ({ push, refresh: vi.fn() }), usePathname: () => "/studio/model/person" }));

const { FilterBar } = await import("./model/filter-bar");

function column(name: string, type: string, filters: string[], extra: Partial<CoreColumn> = {}): CoreColumn {
  return { name, field: name, type, description: name, pii: "none", derived: false, values: [], filters, ...extra };
}

const COLUMNS = [
  column("full_name", "text", ["eq", "ne", "contains", "null", "not_null"]),
  column("gender", "enum", ["eq", "ne", "null", "not_null"], { values: ["female", "male"] }),
  column("date_of_birth", "date", ["eq", "lt", "gt"]),
  column("fee_base_minor", "money", [], { derived: true }),
];

beforeEach(() => push.mockClear());

describe("D-07 filter bar", () => {
  it("offers only the filterable columns and the operators each accepts", () => {
    render(<FilterBar entity="person" columns={COLUMNS} filters={[]} deleted={false} />);
    const fields = screen.getByLabelText("Field");
    expect([...fields.querySelectorAll("option")].map((o) => o.textContent)).toEqual(["Full name", "Gender", "Date of birth"]);
    fireEvent.change(fields, { target: { value: "date_of_birth" } });
    const ops = screen.getByLabelText("Condition");
    expect([...ops.querySelectorAll("option")].map((o) => o.textContent)).toEqual(["is", "before", "after"]);
    expect(screen.getByLabelText("Value")).toHaveAttribute("type", "date");
  });

  it("adds a filter to the ones in the address", () => {
    render(<FilterBar entity="person" columns={COLUMNS} filters={["email:null"]} deleted />);
    fireEvent.change(screen.getByLabelText("Condition"), { target: { value: "contains" } });
    const add = screen.getByRole("button", { name: "Add filter" });
    expect(add).toBeDisabled();
    fireEvent.change(screen.getByLabelText("Value"), { target: { value: " Asha " } });
    fireEvent.click(add);
    expect(push).toHaveBeenCalledWith("/studio/model/person?filter=email%3Anull&filter=full_name%3Acontains%3AAsha&deleted=1");
  });

  it("picks an enum value from its list, and empty checks need none", () => {
    render(<FilterBar entity="person" columns={COLUMNS} filters={[]} deleted={false} />);
    fireEvent.change(screen.getByLabelText("Field"), { target: { value: "gender" } });
    const value = screen.getByLabelText("Value");
    expect([...value.querySelectorAll("option")].map((o) => o.textContent)).toEqual(["Choose…", "female", "male"]);
    fireEvent.change(screen.getByLabelText("Condition"), { target: { value: "null" } });
    expect(screen.queryByLabelText("Value")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Add filter" }));
    expect(push).toHaveBeenCalledWith("/studio/model/person?filter=gender%3Anull");
  });

  it("stops at ten filters and hides itself when nothing can be filtered", () => {
    const ten = Array.from({ length: 10 }, (_, i) => `f${i}:null`);
    const { unmount } = render(<FilterBar entity="person" columns={COLUMNS} filters={ten} deleted={false} />);
    fireEvent.change(screen.getByLabelText("Value"), { target: { value: "x" } });
    expect(screen.getByRole("button", { name: "Add filter" })).toBeDisabled();
    unmount();
    const { container } = render(<FilterBar entity="person" columns={[COLUMNS[3] as CoreColumn]} filters={[]} deleted={false} />);
    expect(container).toBeEmptyDOMElement();
  });
});
