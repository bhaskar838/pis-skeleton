import { defineConfig, devices } from "@playwright/test";

// Performance and resilience (P1-T15) against the compose stack, run beside it (`make test-perf`; on the build server,
// so 2 GiB uploads stay on one machine). No traces or videos: they would hold the large transfers.
export default defineConfig({
  testDir: "./specs",
  testMatch: "**/*.perf.spec.ts",
  timeout: 10 * 60_000,
  expect: { timeout: 15_000 },
  fullyParallel: false,
  workers: 1,
  retries: 0,
  reporter: [["list"], ["html", { open: "never" }]],
  use: {
    baseURL: process.env.E2E_WEB_URL ?? "http://localhost:3000",
    trace: "off",
    video: "off",
    screenshot: "only-on-failure",
  },
  projects: [{ name: "chromium", use: { ...devices["Desktop Chrome"] } }],
});
