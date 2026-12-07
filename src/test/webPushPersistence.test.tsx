import { act, renderHook, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const sdk = vi.hoisted(() => ({ session: vi.fn(), upsert: vi.fn(), from: vi.fn() }));
vi.mock('@/integrations/supabase/client', () => ({ supabase: { auth: { getSession: sdk.session }, from: sdk.from } }));

describe('web push persistence boundary', () => {
  const requestPermission = vi.fn();
  const unsubscribe = vi.fn();
  beforeEach(() => {
    vi.resetModules(); vi.stubEnv('VITE_VAPID_PUBLIC_KEY', 'AQID');
    sdk.session.mockResolvedValue({ data: { session: { user: { id: 'user-1' } } } });
    sdk.upsert.mockResolvedValue({ error: null }); sdk.from.mockReturnValue({ upsert: sdk.upsert });
    requestPermission.mockReset().mockResolvedValue('granted'); unsubscribe.mockReset().mockResolvedValue(true);
    vi.stubGlobal('Notification', { permission: 'default', requestPermission });
    vi.stubGlobal('PushManager', function () {});
    const sub = { endpoint: 'https://push.example/subscription', toJSON: () => ({ keys: { p256dh: 'public-key', auth: 'test-auth' } }), unsubscribe };
    vi.stubGlobal('navigator', { serviceWorker: { getRegistration: vi.fn().mockResolvedValue({ pushManager: {
      getSubscription: vi.fn().mockResolvedValue(null), subscribe: vi.fn().mockResolvedValue(sub),
    } }) } });
  });
  afterEach(() => { vi.unstubAllGlobals(); vi.unstubAllEnvs(); });
  it('saves only against the authenticated account after an explicit opt-in', async () => {
    const { useWebPush } = await import('@/hooks/useWebPush');
    const { result } = renderHook(useWebPush);
    await waitFor(() => expect(result.current.supported).toBe(true));
    expect(requestPermission).not.toHaveBeenCalled();
    await act(async () => { expect(await result.current.subscribe()).toBe(true); });
    expect(sdk.upsert).toHaveBeenCalledWith(expect.objectContaining({ user_id: 'user-1', endpoint: 'https://push.example/subscription' }), { onConflict: 'user_id,endpoint' });
    expect(result.current.subscribed).toBe(true);
  });
  it('rolls back the browser subscription when saving fails', async () => {
    sdk.upsert.mockResolvedValue({ error: { message: 'write refused' } });
    const { useWebPush } = await import('@/hooks/useWebPush'); const { result } = renderHook(useWebPush);
    await act(async () => { expect(await result.current.subscribe()).toBe(false); });
    expect(unsubscribe).toHaveBeenCalledTimes(1);
    expect(result.current.subscribed).toBe(false);
    expect(result.current.error).toBe('subscription_save_failed');
  });
  it('does not ask for permission or write while signed out', async () => {
    sdk.session.mockResolvedValue({ data: { session: null } });
    const { useWebPush } = await import('@/hooks/useWebPush'); const { result } = renderHook(useWebPush);
    sdk.upsert.mockClear();
    await act(async () => { expect(await result.current.subscribe()).toBe(false); });
    expect(requestPermission).not.toHaveBeenCalled(); expect(sdk.upsert).not.toHaveBeenCalled();
  });
});