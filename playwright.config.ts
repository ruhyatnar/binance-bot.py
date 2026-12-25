import crypto from "node:crypto";
import { defineConfig, devices } from "@playwright/test";

const explicitUrl = process.env.BOT_E2E_URL?.trim();
const port = process.env.BOT_E2E_PORT?.trim() || "18765";
const useIsolatedServer = !explicitUrl;
const resolvedUrl = explicitUrl || `http://127.0.0.1:${port}`;

if (useIsolatedServer) {
  const throwawayToken = crypto.randomBytes(16).toString("hex");
  process.env.BOT_E2E_URL = resolvedUrl;
  process.env.BOT_ADMIN_TOKEN = throwawayToken;
}

export default defineConfig({
  testDir: "./tests/e2e",
  fullyParallel: false,
  forbidOnly: !!process.env.CI,
  retries: process.env.CI ? 2 : 0,
  workers: 1,
  reporter: [["html", { open: "never" }]],
  use: {
    baseURL: resolvedUrl,
    trace: "on-first-retry",
    screenshot: "only-on-failure",
    video: "retain-on-failure",
  },
  ...(useIsolatedServer
    ? {
        webServer: {
          command: "./venv/bin/python tests/e2e/isolated_server.py",
          url: `${resolvedUrl}/api/v1/health`,
          reuseExistingServer: false,
          timeout: 30_000,
          gracefulShutdown: { signal: "SIGTERM", timeout: 5_000 },
          env: {
            ...process.env,
            BOT_E2E_PORT: port,
            BOT_E2E_URL: resolvedUrl,
            BOT_ADMIN_TOKEN: process.env.BOT_ADMIN_TOKEN!,
          },
        },
      }
    : {}),
  projects: [
    {
      name: "chromium",
      use: {
        ...devices["Desktop Chrome"],
        launchOptions: {
          args: ["--no-sandbox", "--disable-gpu", "--disable-dev-shm-usage"],
        },
      },
    },
  ],
});
