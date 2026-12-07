// The Canonical Business Model's types for the web apps (SPEC §6.3, ADR-0041). Everything in ./generated comes from
// the Python models in packages/py/dcs_cbm (`make codegen`); this file only adds small helpers over it.
import { CBM_ENTITIES, type CbmEntityInfo, type CbmEntityName, type CbmFieldInfo } from "./generated/cbm";

export * from "./generated/cbm";

/** Entity names in the model's order. */
export const CBM_ENTITY_NAMES = Object.keys(CBM_ENTITIES) as CbmEntityName[];

export function isCbmEntity(name: string): name is CbmEntityName {
  return Object.hasOwn(CBM_ENTITIES, name);
}

export function cbmEntity(name: CbmEntityName): CbmEntityInfo {
  return CBM_ENTITIES[name];
}

/** The fields of an entity a person may see without extra rights: everything except sensitive identifiers. */
export function visibleFields(name: CbmEntityName): [string, CbmFieldInfo][] {
  return Object.entries(CBM_ENTITIES[name].fields).filter(([, f]) => f.pii !== "sensitive_pii");
}
