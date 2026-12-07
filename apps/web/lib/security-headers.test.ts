import { contentSecurityPolicy, securityHeaders } from "./security-headers";

function directive(csp: string, name: string): string[] {
  const found = csp.split("; ").find((d) => d.startsWith(`${name} `));
  return found ? found.split(" ").slice(1) : [];
}

describe("content security policy", () => {
  it("lets the browser send files to the tus endpoint and listen to the realtime gateway", () => {
    const csp = contentSecurityPolicy({
      NODE_ENV: "production",
      NEXT_PUBLIC_REALTIME_URL: "wss://realtime.dcs.example/v1/events",
      TUS_PUBLIC_URL: "https://upload.dcs.example/v1/tus/",
    });
    expect(directive(csp, "connect-src")).toEqual(["'self'", "wss://realtime.dcs.example", "https://upload.dcs.example"]);
  });

  it("defaults to the compose stack's endpoints", () => {
    const connect = directive(contentSecurityPolicy({ NODE_ENV: "production" }), "connect-src");
    expect(connect).toContain("http://localhost:1080");
    expect(connect).toContain("ws://localhost:8003");
  });

  it("allows eval and the dev server's socket only in development", () => {
    const dev = contentSecurityPolicy({ NODE_ENV: "development" });
    const prod = contentSecurityPolicy({ NODE_ENV: "production" });
    expect(directive(dev, "script-src")).toContain("'unsafe-eval'");
    expect(directive(prod, "script-src")).not.toContain("'unsafe-eval'");
    expect(directive(dev, "connect-src")).toContain("ws://localhost:3000");
    expect(directive(prod, "connect-src")).not.toContain("ws://localhost:3000");
  });

  it("posts sign-in forms only to the app and the identity provider", () => {
    const csp = contentSecurityPolicy({ AUTH_KEYCLOAK_ISSUER: "https://id.dcs.example/realms/dcs" });
    expect(directive(csp, "form-action")).toEqual(["'self'", "https://id.dcs.example"]);
    expect(directive(csp, "frame-ancestors")).toEqual(["'none'"]);
  });

  it("sends the CSP with the other security headers", () => {
    const keys = securityHeaders({}).map((h) => h.key);
    expect(keys).toEqual([
      "Content-Security-Policy",
      "Strict-Transport-Security",
      "X-Content-Type-Options",
      "X-Frame-Options",
      "Referrer-Policy",
      "Permissions-Policy",
      "Cross-Origin-Opener-Policy",
    ]);
  });
});
