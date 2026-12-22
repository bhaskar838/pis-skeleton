/**
 * O-05, the onboarding status (P4-T9d, ADR-0146): one timeline from connected to toolkit ready, each stage read from
 * an API that already counts it (sources and their runs, datasets, open reviews, the DRP, the toolkit's
 * recommendation). Nothing is decided here, and a part the person may not read is said to be hidden, never guessed.
 */
import type { DatasetSummary, DrpSnapshot, Recommendation, ReviewList, Source } from "@dcs/api-client";

import { readinessTile } from "./home";

export type StageState = "done" | "active" | "needs_you" | "waiting" | "hidden";

export interface Stage {
  key: "connected" | "ingesting" | "profiling" | "mapping" | "readiness" | "toolkit";
  label: string;
  state: StageState;
  detail: string;
  href?: string;
}

/** What O-05 read; `null` where the person may not read it or the API did not answer. */
export interface StatusInputs {
  sources: Source[] | null;
  datasets: DatasetSummary[] | null;
  reviews: ReviewList | null;
  drp: DrpSnapshot | null;
  /** False when the person may not read the DRP, so a missing one is hidden rather than "not yet". */
  drpReadable: boolean;
  recommendation: Recommendation | null;
  recommendationReadable: boolean;
}

const RUNNING = new Set(["queued", "running"]);
const FAILED = new Set(["failed", "quarantined"]);

function plural(n: number, word: string): string {
  return `${n} ${word}${n === 1 ? "" : "s"}`;
}

const HIDDEN = (key: Stage["key"], label: string): Stage => ({
  key,
  label,
  state: "hidden",
  detail: "Your role does not show this step",
});

function connected(sources: Source[] | null): Stage {
  const label = "Connected";
  if (sources === null) return HIDDEN("connected", label);
  if (sources.length === 0)
    return {
      key: "connected",
      label,
      state: "active",
      detail: "Connect an app or upload files",
      href: "/onboarding/plan",
    };
  const reauth = sources.filter((s) => s.status === "needs_reauth").length;
  if (reauth > 0) {
    return {
      key: "connected",
      label,
      state: "needs_you",
      detail: `${plural(reauth, "source")} to sign in to again`,
      href: "/sources",
    };
  }
  return {
    key: "connected",
    label,
    state: "done",
    detail: `${plural(sources.length, "source")} connected`,
    href: "/sources",
  };
}

function ingesting(sources: Source[] | null): Stage {
  const label = "Ingesting";
  if (sources === null) return HIDDEN("ingesting", label);
  if (sources.length === 0)
    return { key: "ingesting", label, state: "waiting", detail: "Starts once a source is connected" };
  if (sources.some((s) => s.last_run && RUNNING.has(s.last_run.status))) {
    return { key: "ingesting", label, state: "active", detail: "Reading your data", href: "/sources" };
  }
  const failed = sources.filter((s) => s.last_run && FAILED.has(s.last_run.status)).length;
  if (failed > 0)
    return {
      key: "ingesting",
      label,
      state: "needs_you",
      detail: `${plural(failed, "source")} whose last run failed`,
      href: "/sources",
    };
  const rows = sources.reduce((n, s) => n + s.rows, 0);
  if (sources.some((s) => s.last_success_at))
    return {
      key: "ingesting",
      label,
      state: "done",
      detail: `${plural(rows, "row")} read`,
      href: "/sources",
    };
  return { key: "ingesting", label, state: "waiting", detail: "Waiting for the first data" };
}

function profiling(datasets: DatasetSummary[] | null): Stage {
  const label = "Profiling";
  if (datasets === null) return HIDDEN("profiling", label);
  const live = datasets.filter((d) => d.status !== "archived");
  if (live.length === 0)
    return { key: "profiling", label, state: "waiting", detail: "Starts with the first dataset" };
  const profiled = live.filter((d) => d.status === "profiled").length;
  if (profiled < live.length) {
    return {
      key: "profiling",
      label,
      state: "active",
      detail: `${profiled} of ${plural(live.length, "dataset")} profiled`,
      href: "/studio/datasets",
    };
  }
  return {
    key: "profiling",
    label,
    state: "done",
    detail: `${plural(live.length, "dataset")} profiled`,
    href: "/studio/datasets",
  };
}

function mapping(inputs: StatusInputs, profiledAny: boolean | null): Stage {
  const label = "Mapping";
  if (inputs.reviews === null) return HIDDEN("mapping", label);
  const n = inputs.reviews.items.length;
  if (n > 0) {
    const count = inputs.reviews.next_cursor ? `${n}+` : String(n);
    return {
      key: "mapping",
      label,
      state: "needs_you",
      detail: `Needs you: ${count}`,
      href: "/studio/reviews",
    };
  }
  if (inputs.drp)
    return {
      key: "mapping",
      label,
      state: "done",
      detail: "Your data is mapped to the model",
      href: "/studio/mapping",
    };
  if (profiledAny)
    return { key: "mapping", label, state: "active", detail: "Mapping your data to the model" };
  return { key: "mapping", label, state: "waiting", detail: "Starts once a dataset is profiled" };
}

function readiness(inputs: StatusInputs): Stage {
  const label = "Readiness";
  if (!inputs.drpReadable) return HIDDEN("readiness", label);
  if (!inputs.drp)
    return { key: "readiness", label, state: "waiting", detail: "Measured after the first load" };
  return {
    key: "readiness",
    label,
    state: "done",
    detail: readinessTile(inputs.drp).value,
    href: "/studio/readiness",
  };
}

function toolkit(inputs: StatusInputs): Stage {
  const label = "Toolkit ready";
  if (!inputs.recommendationReadable) return HIDDEN("toolkit", label);
  const rec = inputs.recommendation;
  if (rec) {
    const offered = rec.items.filter((i) => i.status === "primary" || i.status === "secondary").length;
    return {
      key: "toolkit",
      label,
      state: "done",
      detail: offered > 0 ? `${plural(offered, "tool")} recommended` : "Assessed: no tool fits your data yet",
      href: "/toolkit/recommendation",
    };
  }
  if (inputs.drp)
    return { key: "toolkit", label, state: "active", detail: "Assessing which tools fit your data" };
  return { key: "toolkit", label, state: "waiting", detail: "Assessed once your data is ready" };
}

/** The six stages, in order (SPEC §9 O-05). */
export function stages(inputs: StatusInputs): Stage[] {
  const live = inputs.datasets?.filter((d) => d.status !== "archived") ?? null;
  const profiledAny = live === null ? null : live.some((d) => d.status === "profiled");
  return [
    connected(inputs.sources),
    ingesting(inputs.sources),
    profiling(inputs.datasets),
    mapping(inputs, profiledAny),
    readiness(inputs),
    toolkit(inputs),
  ];
}

/** "Needs you: N" for the whole timeline: the stages waiting for a person. */
export function needsYou(list: Stage[]): number {
  return list.filter((s) => s.state === "needs_you").length;
}

/** Done once the toolkit is: the onboarding is over. */
export function finished(list: Stage[]): boolean {
  return list.find((s) => s.key === "toolkit")?.state === "done";
}

/** The events that change a stage: O-05 reads again when one arrives. */
export const EVENTS = [
  "source.status",
  "sync.status",
  "ingestion.batch.committed",
  "dataset.profiled",
  "mapping.spec_proposed",
  "review.opened",
  "drp.updated",
  "toolkit.recommendation_updated",
];
