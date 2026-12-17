import { defineConfig, devices } from "@playwright/test";

// Runs against the compose stack (`make dev`). Keycloak lives at keycloak.localhost, which Chromium resolves to
// 127.0.0.1 like every *.localhost name.
export default defineConfig({
  testDir: "./specs",
  timeout: 120_000,
  expect: { timeout: 15_000 },
  fullyParallel: false,
  retries: process.env.CI ? 1 : 0,
  // In CI the github reporter turns failures into annotations, which are readable without signing in.
  reporter: process.env.CI ? [["list"], ["github"], ["html", { open: "never" }]] : [["list"], ["html", { open: "never" }]],
  use: {
    baseURL: process.env.E2E_WEB_URL ?? "http://localhost:3000",
    trace: "retain-on-failure",
    screenshot: "only-on-failure",
  },
  // staff.setup.ts signs the staff in once (its first login can happen once per stack) for every journey after it.
  projects: [
    { name: "staff", testMatch: /staff\.setup\.ts/, use: { ...devices["Desktop Chrome"] } },
    { name: "chromium", dependencies: ["staff"], use: { ...devices["Desktop Chrome"] } },
  ],
});
