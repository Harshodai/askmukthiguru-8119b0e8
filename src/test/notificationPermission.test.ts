import { afterEach, describe, expect, it, vi } from 'vitest';
import { fireTestReminder, requestNotificationPermission } from '@/hooks/useMeditationReminder';

describe('notification permission and delivery', () => {
  afterEach(() => vi.unstubAllGlobals());
  it('returns denied without treating it as approval', async () => {
    const requestPermission = vi.fn();
    vi.stubGlobal('Notification', { permission: 'denied', requestPermission });
    expect(await requestNotificationPermission()).toBe('denied');
    expect(requestPermission).not.toHaveBeenCalled();
  });
  it('asks only on explicit request and returns granted', async () => {
    const requestPermission = vi.fn().mockResolvedValue('granted');
    vi.stubGlobal('Notification', { permission: 'default', requestPermission });
    expect(await requestNotificationPermission()).toBe('granted');
    expect(requestPermission).toHaveBeenCalledTimes(1);
  });
  it('uses service worker to deliver the test on mobile browsers', async () => {
    const showNotification = vi.fn().mockResolvedValue(undefined);
    vi.stubGlobal('Notification', { permission: 'granted' });
    vi.stubGlobal('navigator', { serviceWorker: { getRegistration: vi.fn().mockResolvedValue({ showNotification }) } });
    expect(await fireTestReminder(vi.fn())).toBe(true);
    expect(showNotification).toHaveBeenCalledWith('AskMukthiGuru — test reminder', expect.objectContaining({ data: { url: '/practices', deep_link: '/practices' } }));
  });
  it('never sends a notification after denial', async () => {
    vi.stubGlobal('Notification', { permission: 'denied' });
    expect(await fireTestReminder(vi.fn())).toBe(false);
  });
});