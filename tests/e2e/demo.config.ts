import { defineConfig, devices } from "@playwright/test";

import base from "./playwright.config";

// Demo scripts (`pnpm --filter @dcs/e2e demo`): run by hand against a stack, never in CI. A demo that works as staff
// signs in itself (the journeys' staff setup is not run here).
export default defineConfig({
  ...base,
  testDir: "./demo",
  testMatch: "*.demo.ts",
  retries: 0,
  reporter: [["list"]],
  projects: [{ name: "chromium", use: { ...devices["Desktop Chrome"] } }],
});
