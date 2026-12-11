/**
 * M-11 Model Gateway (ADR-0076): how the console shows the meter's figures. control-api counts and sums them; this
 * only formats them and compares a month's spend with the panel's budget.
 */
export const WINDOWS = [7, 30, 90] as const;
export type WindowDays = (typeof WINDOWS)[number];

export function windowOf(value: string | undefined): WindowDays {
  const n = Number(value);
  return (WINDOWS as readonly number[]).includes(n) ? (n as WindowDays) : 30;
}

/** Millionths of a US dollar as dollars: cents from a dollar up, four places below (a call costs fractions of a cent). */
export function usd(micros: number): string {
  const dollars = micros / 1_000_000;
  return `$${dollars.toFixed(Math.abs(dollars) >= 1 ? 2 : 4)}`;
}

export function share(part: number, whole: number): string {
  return whole > 0 ? `${Math.round((part / whole) * 100)} %` : "—";
}

/** A month's spend against the panel's monthly budget per organisation (whole US dollars). */
export function budgetUse(monthCostMicros: number, budgetUsd: number): { text: string; over: boolean } {
  const budget = budgetUsd * 1_000_000;
  return { text: share(monthCostMicros, budget), over: budget > 0 && monthCostMicros >= budget };
}

export function ms(value: number | null | undefined): string {
  if (value === null || value === undefined) return "—";
  return value >= 1000 ? `${(value / 1000).toFixed(1)} s` : `${value} ms`;
}

/** Calls that did not end with a valid answer: the answer did not fit, the model refused, or the provider failed. */
export function failed(u: { invalid: number; refused: number; errors: number }): number {
  return u.invalid + u.refused + u.errors;
}
