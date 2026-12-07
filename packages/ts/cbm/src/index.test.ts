import { describe, expect, it } from "vitest";

import { CBM_ENTITIES, CBM_ENTITY_NAMES, CBM_SCHEMA_REVISION, cbmEntity, isCbmEntity, visibleFields } from "./index";

describe("CBM types", () => {
  it("lists the generated entities in model order", () => {
    expect(CBM_ENTITY_NAMES.slice(0, 2)).toEqual(["party", "person"]);
    expect(CBM_SCHEMA_REVISION).toMatch(/^\d{4}$/);
  });

  it("recognises entity names", () => {
    expect(isCbmEntity("membership")).toBe(true);
    expect(isCbmEntity("toString")).toBe(false);
    expect(isCbmEntity("nope")).toBe(false);
  });

  it("describes every field", () => {
    for (const name of CBM_ENTITY_NAMES) {
      const entity = cbmEntity(name);
      expect(entity.label.length).toBeGreaterThan(0);
      for (const field of Object.values(entity.fields)) {
        expect(field.description.length).toBeGreaterThan(0);
        if (field.type === "enum") expect(field.values?.length).toBeGreaterThan(0);
        if (field.type === "ref") expect(isCbmEntity(field.ref ?? "")).toBe(true);
      }
    }
  });

  it("keeps sensitive identifiers out of the visible fields", () => {
    expect(CBM_ENTITIES.identifier.fields.secret_value?.pii).toBe("sensitive_pii");
    expect(visibleFields("identifier").map(([n]) => n)).not.toContain("secret_value");
    expect(visibleFields("identifier").map(([n]) => n)).toContain("scheme");
  });
});
