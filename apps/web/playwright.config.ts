import { defineConfig, devices } from "@playwright/test";

// The stack under test is booted separately (docker compose with the e2e
// overlay), so there is no webServer here. Point the run at a different origin
// with E2E_BASE_URL when the stack is not on the default port.
const baseURL = process.env.E2E_BASE_URL ?? "http://localhost:3000";

export default defineConfig({
  testDir: "./e2e",
  // A replayed crawl runs behind a small per response delay, so give the whole
  // flow room to reach the finished file.
  timeout: 60_000,
  expect: { timeout: 30_000 },
  fullyParallel: false,
  reporter: "list",
  use: {
    baseURL,
    trace: "on-first-retry",
  },
  projects: [{ name: "chromium", use: { ...devices["Desktop Chrome"] } }],
});
