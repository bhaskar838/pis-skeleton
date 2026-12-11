import type { ReviewItem } from "@dcs/api-client";
import { describe, expect, it } from "vitest";

import {
  bulkAcceptable,
  bulkRejectable,
  bulkSummary,
  byPriority,
  failedChecks,
  itemHref,
  kindLabel,
  priority,
  queueHref,
  reasonText,
  specOf,
} from "./reviews";

const DATASET = "8b0c6f0e-6d0e-4a59-9a2f-6b2f6a8e1c11";

function item(kind: string, payload: Record<string, unknown>, extra: Partial<ReviewItem> = {}): ReviewItem {
  return {
    id: crypto.randomUUID(),
    kind,
    status: "open",
    dataset_id: DATASET,
    dataset_name: "Members",
    batch_id: null,
    payload,
    created_at: "2026-12-11T09:00:00Z",
    resolved_at: null,
    resolved_by: null,
    ...extra,
  };
}

const spec = (reasons: string[], extra: Partial<ReviewItem> = {}) =>
  item("mapping_spec", { spec_id: "spec-1", version: 2, target_entity: "person", reasons, failed_checks: [] }, extra);

describe("review items", () => {
  it("are ranked by what holds data back", () => {
    expect(priority(item("dataset_unmapped", { reasons: ["no target"] }))).toBe("high");
    expect(priority(spec(["not_auto_acceptable", "dry_run_failed"]))).toBe("high");
    expect(priority(spec(["not_auto_acceptable", "dry_run_failed", "live_version"]))).toBe("medium"); // the live one loads
    expect(priority(spec(["not_auto_acceptable"]))).toBe("medium");
    expect(priority(spec(["dry_run_missing"]))).toBe("medium");
    expect(priority(spec(["not_auto_acceptable", "live_version"]))).toBe("low");
    expect(priority(item("drift", {}))).toBe("medium"); // a later phase's kind
  });

  it("sort most urgent first, then newest first", () => {
    const old = spec(["not_auto_acceptable"], { created_at: "2026-12-10T09:00:00Z" });
    const recent = spec(["not_auto_acceptable"], { created_at: "2026-12-11T10:00:00Z" });
    const low = spec(["live_version"], { created_at: "2026-12-11T11:00:00Z" });
    const high = item("dataset_unmapped", {}, { created_at: "2026-12-01T00:00:00Z" });
    expect(byPriority([old, low, recent, high])).toEqual([high, recent, old, low]);
  });

  it("say why in plain words, and pass a dataset's notes through", () => {
    expect(reasonText("dry_run_failed")).toBe("The dry run did not pass");
    expect(reasonText("no column looks like a key")).toBe("no column looks like a key");
    expect(kindLabel("mapping_spec")).toBe("Mapping to check");
    expect(kindLabel("data_quality")).toBe("data quality");
    expect(failedChecks(item("mapping_spec", { failed_checks: ["keys_unique", 3] }))).toEqual(["keys_unique"]);
  });

  it("are accepted together only when the dry run passed and nothing live is replaced", () => {
    expect(bulkAcceptable(spec(["not_auto_acceptable"]))).toBe(true);
    expect(bulkAcceptable(spec(["edited"]))).toBe(true);
    for (const why of ["dry_run_failed", "dry_run_missing", "live_version"]) {
      expect(bulkAcceptable(spec(["not_auto_acceptable", why]))).toBe(false);
      expect(bulkRejectable(spec(["not_auto_acceptable", why]))).toBe(true);
    }
    expect(bulkRejectable(item("dataset_unmapped", {}))).toBe(false);
    expect(bulkRejectable(spec([], { status: "resolved" }))).toBe(false);
    expect(specOf(item("mapping_spec", { spec_id: 7 }))).toBeNull();
    expect(specOf(spec([], { dataset_id: null }))).toBeNull();
    expect(specOf(spec([]))).toEqual({ specId: "spec-1", datasetId: DATASET });
  });

  it("link to where a person deals with them", () => {
    expect(itemHref(spec([]))).toBe(`/studio/mapping/${DATASET}?version=2`);
    expect(itemHref(item("dataset_unmapped", {}))).toBe(`/studio/mapping/${DATASET}`);
    expect(itemHref(item("drift", {}))).toBe(`/studio/datasets/${DATASET}`);
    expect(itemHref(item("drift", {}, { dataset_id: null }))).toBeNull();
  });

  it("keep the queue's filters in its URL", () => {
    expect(queueHref("open")).toBe("/studio/reviews");
    expect(queueHref("resolved", "mapping_spec", "abc")).toBe("/studio/reviews?status=resolved&kind=mapping_spec&cursor=abc");
  });

  it("sum up a bulk action", () => {
    expect(bulkSummary("accept", [{ specId: "a", ok: true }])).toBe("1 version accepted.");
    expect(bulkSummary("reject", [{ specId: "a", ok: true }, { specId: "b", ok: false, error: "x" }, { specId: "c", ok: true }])).toBe(
      "2 versions rejected; 1 could not be.",
    );
  });
});
