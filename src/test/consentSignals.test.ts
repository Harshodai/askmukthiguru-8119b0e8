import { beforeEach, describe, expect, it, vi } from 'vitest';
import { canTrack, onConsentChange, readChoice, saveChoices } from '@/lib/consent';

describe('analytics permission', () => {
  const gtag = vi.fn();
  beforeEach(() => { localStorage.clear(); gtag.mockClear(); vi.stubGlobal('gtag', gtag); });
  it('saves acceptance and updates analytics only', async () => {
    saveChoices({ analytics: 'granted' });
    expect(readChoice('analytics')).toBe('granted');
    expect(await canTrack('analytics')).toBe(true);
    expect(gtag).toHaveBeenCalledWith('consent', 'update', { analytics_storage: 'granted' });
    expect(readChoice('advertising')).toBeNull();
  });
  it('saves rejection and prevents analytics', async () => {
    saveChoices({ analytics: 'denied' });
    expect(await canTrack('analytics')).toBe(false);
    expect(gtag).toHaveBeenCalledWith('consent', 'update', { analytics_storage: 'denied' });
  });
  it('notifies listeners after a choice and cross-tab updates', () => {
    const changed = vi.fn(); const stop = onConsentChange(changed);
    saveChoices({ analytics: 'denied' });
    window.dispatchEvent(new StorageEvent('storage', { key: 'cookie_consent_analytics' }));
    expect(changed).toHaveBeenCalledTimes(2); stop();
  });
});