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

export function contentSecurityPolicy(env: HeaderEnv): string {
  const dev = env.NODE_ENV !== "production";
  const issuerOrigin = new URL(env.AUTH_KEYCLOAK_ISSUER ?? "http://keycloak.localhost:8080/realms/dcs").origin;
  const realtimeOrigin = (env.NEXT_PUBLIC_REALTIME_URL ?? "ws://localhost:8003/v1/events").replace(/\/v1\/events$/, "");
  const uploadOrigin = new URL(env.TUS_PUBLIC_URL ?? "http://localhost:1080/v1/tus/").origin;
  // Next.js needs inline scripts for hydration; tighten to nonces with the Phase 9 hardening work.
  return [
    "default-src 'self'",
    `script-src 'self' 'unsafe-inline'${dev ? " 'unsafe-eval'" : ""}`,
    "style-src 'self' 'unsafe-inline'",
    "img-src 'self' data: blob:",
    "font-src 'self' data:",
    `connect-src 'self' ${realtimeOrigin} ${uploadOrigin}${dev ? " ws://localhost:3000" : ""}`,
    `form-action 'self' ${issuerOrigin}`,
    "frame-ancestors 'none'",
    "base-uri 'self'",
    "object-src 'none'",
  ].join("; ");
}

export function securityHeaders(env: HeaderEnv): { key: string; value: string }[] {
  return [
    { key: "Content-Security-Policy", value: contentSecurityPolicy(env) },
    { key: "Strict-Transport-Security", value: "max-age=63072000; includeSubDomains; preload" },
    { key: "X-Content-Type-Options", value: "nosniff" },
    { key: "X-Frame-Options", value: "DENY" },
    { key: "Referrer-Policy", value: "strict-origin-when-cross-origin" },
    { key: "Permissions-Policy", value: "camera=(), microphone=(), geolocation=()" },
    { key: "Cross-Origin-Opener-Policy", value: "same-origin" },
  ];
}
