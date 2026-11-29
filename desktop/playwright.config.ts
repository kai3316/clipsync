import { defineConfig } from "@playwright/test";

export default defineConfig({
  testDir: "./e2e",
  outputDir: "./test-results",
  // No `channel`: the suite runs locally (there is no CI job for it) against
  // whichever chromium revision Playwright bundles (`npx playwright install
  // chromium`).  Pinning Edge made the suite depend on a browser a clean
  // machine does not carry.
  use: { baseURL: "http://127.0.0.1:1420", headless: true },
  webServer: {
    command: "npm run dev",
    url: "http://127.0.0.1:1420",
    reuseExistingServer: true,
    timeout: 30_000,
  },
});
