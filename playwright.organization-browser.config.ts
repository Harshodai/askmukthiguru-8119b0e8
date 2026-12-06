import { defineConfig, devices } from '@playwright/test';
if (process.env.SUPABASE_URL !== 'http://127.0.0.1:55321' || !process.env.SUPABASE_ANON_KEY) {
  throw new Error('Disposable Supabase Auth on 127.0.0.1:55321 is required');
}
export default defineConfig({
  testDir: './tests/e2e', testMatch: 'organization-workbench-real.spec.ts', timeout: 60_000,
  workers: 1, retries: 0, reporter: [['list']],
  use: { ...devices['Desktop Chrome'], baseURL: 'http://127.0.0.1:4176', serviceWorkers: 'block',
    launchOptions: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE ? { executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE } : {} },
  webServer: { command: 'npm run build && npm run preview -- --host 127.0.0.1 --port 4176 --strictPort',
    url: 'http://127.0.0.1:4176', timeout: 120_000, reuseExistingServer: false,
    env: { VITE_BACKEND_URL: 'http://127.0.0.1:55326', VITE_SUPABASE_URL: process.env.SUPABASE_URL,
      VITE_SUPABASE_PUBLISHABLE_KEY: process.env.SUPABASE_ANON_KEY, VITE_GOOGLE_CLIENT_ID: '' } },
});
