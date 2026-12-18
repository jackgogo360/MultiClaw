import fs from "node:fs";
import path from "node:path";
import { defineConfig } from "@playwright/test";

const port = Number(process.env.E2E_PORT ?? 15899);
const baseURL = `http://127.0.0.1:${port}`;
const repoRoot = path.resolve(import.meta.dirname, "..");
const chromePath = "/usr/bin/google-chrome";
const useSystemChrome =
  !process.env.PLAYWRIGHT_CHROMIUM_USE_BUNDLED && fs.existsSync(chromePath);

export default defineConfig({
  testDir: "./e2e",
  timeout: 45_000,
  expect: { timeout: 10_000 },
  fullyParallel: false,
  workers: 1,
  retries: process.env.CI ? 1 : 0,
  use: {
    baseURL,
    headless: true,
    launchOptions: useSystemChrome ? { executablePath: chromePath } : {},
    trace: "retain-on-failure",
  },
  webServer: {
    command: `E2E_PORT=${port} uv run python frontend/e2e/e2e_server.py`,
    cwd: repoRoot,
    url: `${baseURL}/api/health`,
    timeout: 60_000,
    reuseExistingServer: false,
  },
});
