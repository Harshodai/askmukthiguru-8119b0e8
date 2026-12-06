import { defineConfig, devices } from '@playwright/test';
import { discoverLocalSupabaseConfig } from './tests/e2e/support';

const localAuth = discoverLocalSupabaseConfig();
const backendUrl = process.env.LEARNING_PATH_BACKEND_URL || 'http://127.0.0.1:55472';
const previewUrl = process.env.LEARNING_PATH_PREVIEW_URL || 'http://127.0.0.1:4174';

export default defineConfig({
  testDir: './tests/e2e',
  testMatch: 'learning-paths-real-backend.spec.ts',
  timeout: 45_000,
  expect: { timeout: 7_500 },
  fullyParallel: false,
  workers: 1,
  retries: 0,
  reporter: [['list']],
  outputDir: 'test-results/learning-path-browser',
  use: {
    ...devices['Pixel 5'],
    baseURL: previewUrl,
    serviceWorkers: 'block',
    trace: 'retain-on-failure',
    screenshot: 'only-on-failure',
    video: 'retain-on-failure',
    launchOptions: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE
      ? { executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE }
      : {},
  },
  webServer: {
    command: 'npm run build && npm run preview -- --host 127.0.0.1 --port 4174 --strictPort',
    url: previewUrl,
    timeout: 120_000,
    reuseExistingServer: false,
    env: {
      VITE_BACKEND_URL: backendUrl,
      VITE_SUPABASE_URL: localAuth.supabaseUrl,
      VITE_SUPABASE_PUBLISHABLE_KEY: localAuth.anonKey,
      VITE_GOOGLE_CLIENT_ID: '',
    },
  },
});
