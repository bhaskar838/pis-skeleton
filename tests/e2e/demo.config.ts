import { defineConfig } from "@playwright/test";

import base from "./playwright.config";

// Demo scripts (`pnpm --filter @dcs/e2e demo`): run by hand against a stack, never in CI.
export default defineConfig({ ...base, testDir: "./demo", testMatch: "*.demo.ts", retries: 0, reporter: [["list"]] });
