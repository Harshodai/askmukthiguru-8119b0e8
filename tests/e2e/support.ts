import { expect, type Page } from '@playwright/test';
import { spawnSync } from 'node:child_process';

export interface SupabaseConfig {
  supabaseUrl: string;
  anonKey: string;
  serviceRoleKey: string;
}

export function discoverLocalSupabaseConfig(): SupabaseConfig {
  let { SUPABASE_URL: url, SUPABASE_ANON_KEY: anonKey, SUPABASE_SERVICE_ROLE_KEY: serviceRoleKey } = process.env;
  if (!url || !anonKey || !serviceRoleKey) {
    const result = spawnSync('supabase', ['status', '--output', 'json'], {
      encoding: 'utf8',
      timeout: 5_000,
    });
    if (result.status !== 0 || !result.stdout?.includes('{')) {
      throw new Error('Start local Supabase or supply its test credentials.');
    }
    const local = JSON.parse(result.stdout.slice(result.stdout.indexOf('{')));
    ({ API_URL: url, ANON_KEY: anonKey, SERVICE_ROLE_KEY: serviceRoleKey } = local);
  }
  const endpoint = new URL(url ?? '');
  if (!['127.0.0.1', 'localhost', '[::1]'].includes(endpoint.hostname) || !anonKey || !serviceRoleKey) {
    throw new Error('Synthetic account provisioning requires local Supabase.');
  }
  return { supabaseUrl: endpoint.origin, anonKey, serviceRoleKey };
}

export async function dismissSafetyDisclaimer(page: Page): Promise<void> {
  const dialog = page.locator('[role="dialog"][aria-labelledby="safety-disclaimer-title"]');
  await dialog.waitFor({ state: 'visible', timeout: 1_500 }).catch(() => {});
  if (!(await dialog.isVisible().catch(() => false))) return;

  const begin = dialog.getByRole('button', { name: /begin.*journey|i understand/i });
  const close = dialog.getByRole('button', { name: /close/i });
  if (await begin.isVisible().catch(() => false)) {
    await begin.click();
  } else {
    await close.click();
  }
  await expect(dialog).toBeHidden({ timeout: 5_000 });
}

/**
 * Decide the cookie consent banner the way a seeker would. It is fixed to the
 * bottom edge and appears after the safety notice, so on a phone it can sit on
 * top of bottom-of-screen controls until it is dismissed.
 */
export async function dismissCookieBanner(page: Page): Promise<void> {
  const banner = page.locator('[role="dialog"][aria-label*="cookies" i]');
  try {
    await banner.waitFor({ state: 'visible', timeout: 3_000 });
  } catch {
    return;
  }
  await banner.getByRole('button', { name: /reject/i }).click();
  await expect(banner).toBeHidden({ timeout: 5_000 });
}
