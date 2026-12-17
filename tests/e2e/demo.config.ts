import { defineConfig, devices } from "@playwright/test";

import base from "./playwright.config";

// Demo scripts (`pnpm --filter @dcs/e2e demo`): run by hand against a stack, never in CI. The staff setup runs first,
// as for the journeys (a demo that works as staff uses its session); on a stack whose staff signed in before it is
// skipped, and so are a demo's staff steps.
export default defineConfig({
  ...base,
  testDir: "./demo",
  testMatch: "*.demo.ts",
  retries: 0,
  reporter: [["list"]],
  projects: [
    { name: "staff", testDir: "./specs", testMatch: /staff\.setup\.ts/, use: { ...devices["Desktop Chrome"] } },
    { name: "chromium", dependencies: ["staff"], use: { ...devices["Desktop Chrome"] } },
  ],
});
