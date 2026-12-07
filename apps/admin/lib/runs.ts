/** Pure helpers for a tenant's sources and runs in M-03 (ADR-0040). Staff see codes, not the customer's wording. */

export type Tone = "neutral" | "primary" | "success" | "warning" | "danger";

const CHANNELS: Record<string, string> = {
  upload: "Browser upload",
  email: "E-mail in",
  sftp: "SFTP drop",
  concierge: "Concierge",
};

export function channelLabel(channel: string): string {
  return CHANNELS[channel] ?? channel;
}

const TONES: Record<string, Tone> = {
  active: "success",
  paused: "warning",
  error: "danger",
  queued: "neutral",
  running: "primary",
  succeeded: "success",
  partial: "warning",
  failed: "danger",
  quarantined: "warning",
};

/** Badge colour for a source or run status. */
export function statusTone(status: string | null | undefined): Tone {
  return (status && TONES[status]) || "neutral";
}

const UNITS = ["B", "KB", "MB", "GB", "TB"] as const;

/** Bytes in the largest unit that keeps the number at or above 1 (1,024 steps), one decimal past bytes. */
export function formatSize(bytes: number | null | undefined): string {
  if (bytes === null || bytes === undefined || !Number.isFinite(bytes) || bytes < 0) return "—";
  let value = bytes;
  let unit = 0;
  while (value >= 1024 && unit < UNITS.length - 1) {
    value /= 1024;
    unit += 1;
  }
  return unit === 0 ? `${value} B` : `${value.toFixed(1)} ${UNITS[unit]}`;
}

/** An ISO timestamp as "YYYY-MM-DD HH:MM:SS" in UTC, as the rest of M-03 shows times. */
export function utc(iso: string | null | undefined): string {
  return iso ? iso.replace("T", " ").slice(0, 19) : "—";
}
