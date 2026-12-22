/**
 * The web app's security headers (`next.config.ts`, fixed at build time). Every origin the browser talks to itself
 * must be in `connect-src`: the realtime gateway (WebSocket) and the tus endpoint, which the browser sends files to
 * directly (ADR-0014). Without the tus origin the browser blocked every upload before sending a byte (found by the
 * P1-T15 performance run, the first to upload through a browser).
 */
export interface HeaderEnv {
  NODE_ENV?: string;
  AUTH_KEYCLOAK_ISSUER?: string;
  NEXT_PUBLIC_REALTIME_URL?: string;
  /** The tus endpoint browsers upload to (control-api's `DCS_TUS_PUBLIC_URL`). */
  TUS_PUBLIC_URL?: string;
}

/**
 * S-08 of a drive source picks files (ADR-0148): Google Picker's scripts (apis.google.com, and Google Identity
 * Services, which asks Google for the browser's own short-lived token), its frame (docs.google.com) and the sign-in
 * popup, which must keep its link to the page (`same-origin-allow-popups`). Only that page gets them; every other
 * page keeps the strict policy. OneDrive and Dropbox need none: DCS lists their folders itself.
 */
export const DRIVE_PICKER_PAGE = "/sources/:sourceId([0-9a-fA-F-]{36})";
const GOOGLE_SCRIPTS = ["https://apis.google.com", "https://accounts.google.com"];
const GOOGLE_FRAMES = ["https://docs.google.com", "https://accounts.google.com"];

export interface PolicyOptions {
  drivePicker?: boolean;
}

export function contentSecurityPolicy(env: HeaderEnv, opts: PolicyOptions = {}): string {
  const dev = env.NODE_ENV !== "production";
  const issuerOrigin = new URL(env.AUTH_KEYCLOAK_ISSUER ?? "http://keycloak.localhost:8080/realms/dcs").origin;
  const realtimeOrigin = (env.NEXT_PUBLIC_REALTIME_URL ?? "ws://localhost:8003/v1/events").replace(/\/v1\/events$/, "");
  const uploadOrigin = new URL(env.TUS_PUBLIC_URL ?? "http://localhost:1080/v1/tus/").origin;
  const google = (hosts: string[]) => (opts.drivePicker ? ` ${hosts.join(" ")}` : "");
  // Next.js needs inline scripts for hydration; tighten to nonces with the Phase 9 hardening work.
  return [
    "default-src 'self'",
    `script-src 'self' 'unsafe-inline'${dev ? " 'unsafe-eval'" : ""}${google(GOOGLE_SCRIPTS)}`,
    `style-src 'self' 'unsafe-inline'${google(["https://accounts.google.com"])}`,
    "img-src 'self' data: blob:",
    "font-src 'self' data:",
    `connect-src 'self' ${realtimeOrigin} ${uploadOrigin}${dev ? " ws://localhost:3000" : ""}${google(["https://accounts.google.com"])}`,
    ...(opts.drivePicker ? [`frame-src ${GOOGLE_FRAMES.join(" ")}`] : []),
    `form-action 'self' ${issuerOrigin}`,
    "frame-ancestors 'none'",
    "base-uri 'self'",
    "object-src 'none'",
  ].join("; ");
}

export function securityHeaders(env: HeaderEnv, opts: PolicyOptions = {}): { key: string; value: string }[] {
  return [
    { key: "Content-Security-Policy", value: contentSecurityPolicy(env, opts) },
    { key: "Strict-Transport-Security", value: "max-age=63072000; includeSubDomains; preload" },
    { key: "X-Content-Type-Options", value: "nosniff" },
    { key: "X-Frame-Options", value: "DENY" },
    { key: "Referrer-Policy", value: "strict-origin-when-cross-origin" },
    { key: "Permissions-Policy", value: "camera=(), microphone=(), geolocation=()" },
    { key: "Cross-Origin-Opener-Policy", value: opts.drivePicker ? "same-origin-allow-popups" : "same-origin" },
  ];
}
