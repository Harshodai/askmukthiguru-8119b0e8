import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render } from '@testing-library/react';

const { navigateMock, useLocationMock, onAuthStateChangeMock, isEmailAllowedMock, signOutMock, toastErrorMock, getSessionMock } = vi.hoisted(() => ({
  navigateMock: vi.fn(),
  useLocationMock: vi.fn(() => ({ pathname: '/chat', search: '' })),
  onAuthStateChangeMock: vi.fn(() => ({
    data: { subscription: { unsubscribe: vi.fn() } },
  })),
  isEmailAllowedMock: vi.fn(() => true),
  signOutMock: vi.fn().mockResolvedValue({}),
  toastErrorMock: vi.fn(),
  getSessionMock: vi.fn().mockResolvedValue({ data: { session: null } }),
}));

vi.mock('react-router-dom', () => ({
  useNavigate: () => navigateMock,
  useLocation: () => useLocationMock(),
}));

vi.mock('@/integrations/supabase/client', () => ({
  supabase: {
    auth: {
      onAuthStateChange: onAuthStateChangeMock,
      signOut: signOutMock,
      getSession: getSessionMock,
    },
  },
  isEmailAllowed: isEmailAllowedMock,
}));

vi.mock('@/lib/backendUrl', () => ({
  BACKEND_URL: 'https://backend.example.com',
}));

vi.mock('sonner', () => ({
  toast: {
    error: toastErrorMock,
  },
}));

import { SessionExpiredHandler } from '@/components/common/SessionExpiredHandler';
import { PUSH_DEVICE_STORAGE_KEY } from '@/components/common/PushNotificationsManager';

describe('SessionExpiredHandler', () => {
  beforeEach(() => {
    navigateMock.mockReset();
    useLocationMock.mockReset();
    useLocationMock.mockReturnValue({ pathname: '/chat', search: '' });
    onAuthStateChangeMock.mockClear();
    isEmailAllowedMock.mockReset();
    isEmailAllowedMock.mockReturnValue(true);
    signOutMock.mockReset();
    signOutMock.mockResolvedValue({});
    toastErrorMock.mockReset();
    getSessionMock.mockReset();
    getSessionMock.mockResolvedValue({ data: { session: null } });
    sessionStorage.clear();
    localStorage.clear();
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue({ ok: true }));
  });

  it('does not show toast or redirect on first mount if user was never signed in', () => {
    let authCallback: any;
    (onAuthStateChangeMock as any).mockImplementation((callback) => {
      authCallback = callback;
      return { data: { subscription: { unsubscribe: vi.fn() } } };
    });

    render(<SessionExpiredHandler />);

    // Simulate initial SIGNED_OUT event on mount when user is null
    authCallback('SIGNED_OUT', null);

    expect(toastErrorMock).not.toHaveBeenCalled();
    expect(navigateMock).not.toHaveBeenCalled();
  });

  it('shows toast and redirects on natural SIGNED_OUT event after user was signed in', () => {
    let authCallback: any;
    (onAuthStateChangeMock as any).mockImplementation((callback) => {
      authCallback = callback;
      return { data: { subscription: { unsubscribe: vi.fn() } } };
    });

    render(<SessionExpiredHandler />);

    // Simulate initial SIGNED_IN event with valid user
    authCallback('SIGNED_IN', { user: { email: 'allowed@gmail.com' } });

    localStorage.setItem('askmukthiguru_profile', JSON.stringify({
      id: 'user-a-local-profile', displayName: 'User A', avatarDataUrl: 'data:image/png;base64,private',
      avatarUrl: 'https://example.com/user-a.png', bio: 'private bio',
      prePracticeLog: { counts: { soul_sync: 2, serene_mind: 3, both: 1, none: 4 }, lastAnswer: 'both', lastAnsweredAt: '2026-12-05', history: [{ answer: 'both' }] },
      preferredLanguage: 'hi', theme: 'dark',
    }));

    // Simulate subsequent natural SIGNED_OUT event
    authCallback('SIGNED_OUT', null);

    expect(toastErrorMock).toHaveBeenCalledWith('Your session has ended', expect.any(Object));
    expect(navigateMock).toHaveBeenCalledWith('/auth', { replace: true });
    const after = JSON.parse(localStorage.getItem('askmukthiguru_profile') ?? '{}');
    expect(after.displayName).toBe('Seeker');
    expect(after.avatarDataUrl).toBeNull();
    expect(after.avatarUrl).toBeNull();
    expect(after.bio).toBe('');
    expect(after.prePracticeLog.lastAnswer).toBeNull();
    expect(after.prePracticeLog.lastAnsweredAt).toBeNull();
    expect(after.prePracticeLog.history).toEqual([]);
    expect(after.prePracticeLog.counts).toEqual({ soul_sync: 0, serene_mind: 0, both: 0, none: 0 });
    expect(after.theme).toBe('dark');
    expect(after.preferredLanguage).toBe('hi');
  });

  it('does not show toast but redirects on explicit/auto-triggered signout', async () => {
    let authCallback: any;
    (onAuthStateChangeMock as any).mockImplementation((callback) => {
      authCallback = callback;
      return { data: { subscription: { unsubscribe: vi.fn() } } };
    });

    render(<SessionExpiredHandler />);

    // Simulate initial SIGNED_IN event
    authCallback('SIGNED_IN', { user: { email: 'allowed@gmail.com' } });

    // Simulate explicit signout triggering (sets session storage)
    sessionStorage.setItem('auth_explicit_signout', 'true');

    // Simulate subsequent SIGNED_OUT event
    authCallback('SIGNED_OUT', null);

    expect(toastErrorMock).not.toHaveBeenCalled();
    expect(navigateMock).toHaveBeenCalledWith('/auth', { replace: true });
    expect(sessionStorage.getItem('auth_explicit_signout')).toBeNull(); // verify flag gets cleared
  });

  it('auto-signs out and redirects user with disallowed email domain on mount', async () => {
    let authCallback: any;
    (onAuthStateChangeMock as any).mockImplementation((callback) => {
      authCallback = callback;
      return { data: { subscription: { unsubscribe: vi.fn() } } };
    });
    isEmailAllowedMock.mockReturnValue(false);

    render(<SessionExpiredHandler />);

    // Simulate initial SIGNED_IN event with unallowed email
    await authCallback('SIGNED_IN', { user: { email: 'spam@unallowed.com' } });

    expect(signOutMock).toHaveBeenCalled();
    expect(navigateMock).toHaveBeenCalledWith('/auth', { replace: true });
  });

  it('deactivates the stored push device token on sign-out and clears it', async () => {
    localStorage.setItem(PUSH_DEVICE_STORAGE_KEY, JSON.stringify({ platform: 'android', token: 'device-token-1' }));
    getSessionMock.mockResolvedValue({ data: { session: { access_token: 'access-token-1' } } });

    const { supabase } = await import('@/integrations/supabase/client');
    await supabase.auth.signOut();

    expect(fetch).toHaveBeenCalledWith(
      'https://backend.example.com/api/push/unregister',
      expect.objectContaining({
        method: 'DELETE',
        headers: expect.objectContaining({ Authorization: 'Bearer access-token-1' }),
        body: JSON.stringify({ token: 'device-token-1' }),
      }),
    );
    expect(localStorage.getItem(PUSH_DEVICE_STORAGE_KEY)).toBeNull();
  });

  it('clears account profile data before explicit sign-out and remains safe when repeated', async () => {
    localStorage.setItem('askmukthiguru_profile', JSON.stringify({
      id: 'user-a-local-profile', displayName: 'User A', avatarDataUrl: null,
      bio: 'private bio', prePracticeLog: { counts: { soul_sync: 1, serene_mind: 0, both: 0, none: 0 }, history: [{ answer: 'soul_sync' }] },
      preferredLanguage: 'te', theme: 'light',
    }));

    const { supabase } = await import('@/integrations/supabase/client');
    await supabase.auth.signOut();
    const afterFirstSignOut = JSON.parse(localStorage.getItem('askmukthiguru_profile') ?? '{}');
    await supabase.auth.signOut();
    const afterSecondSignOut = JSON.parse(localStorage.getItem('askmukthiguru_profile') ?? '{}');

    expect(afterSecondSignOut.displayName).toBe('Seeker');
    expect(afterSecondSignOut.bio).toBe('');
    expect(afterSecondSignOut.prePracticeLog.history).toEqual([]);
    expect(afterSecondSignOut.theme).toBe('light');
    expect(afterSecondSignOut.preferredLanguage).toBe('te');
    expect(afterSecondSignOut.id).toBe(afterFirstSignOut.id);
  });

  it('clears account-bound voice and reminder preferences even when other fields are already default', async () => {
    const defaultProfile = {
      id: 'user-a-local-profile', displayName: 'Seeker', avatarDataUrl: null, avatarUrl: null, bio: '',
      preferredLanguage: 'en', guruTone: 'gentle', familiarityLevel: 'seeker', theme: 'system',
      ttsEnabled: false, voiceAutoplay: false, ttsRate: 0.9, preferredVoice: 'priya',
      meditationReminders: false, reminderTimeMinutes: 420,
      prePracticeLog: { counts: { soul_sync: 0, serene_mind: 0, both: 0, none: 0 }, lastAnswer: null, lastAnsweredAt: null, history: [] },
    };
    localStorage.setItem('askmukthiguru_profile', JSON.stringify({
      ...defaultProfile, speaker: 'user-a-voice', voiceAutoplay: true, meditationReminders: true,
    }));

    const { supabase } = await import('@/integrations/supabase/client');
    await supabase.auth.signOut();
    const afterFirstSignOut = JSON.parse(localStorage.getItem('askmukthiguru_profile') ?? '{}');
    await supabase.auth.signOut();
    const afterSecondSignOut = JSON.parse(localStorage.getItem('askmukthiguru_profile') ?? '{}');

    expect(afterSecondSignOut.speaker).toBeUndefined();
    expect(afterSecondSignOut.voiceAutoplay).toBe(false);
    expect(afterSecondSignOut.meditationReminders).toBe(false);
    expect(afterSecondSignOut.reminderTimeMinutes).toBe(420);
    expect(afterSecondSignOut.id).toBe(afterFirstSignOut.id);
  });

  it('skips push unregister when no device token was ever stored', async () => {
    const { supabase } = await import('@/integrations/supabase/client');
    await supabase.auth.signOut();

    expect(fetch).not.toHaveBeenCalled();
  });

  it('does not redirect away from /admin/login when non-admin denial calls signOut', async () => {
    useLocationMock.mockReturnValue({ pathname: '/admin/login', search: '?redirect=%2Fadmin%2Feditorial' });
    let authCallback: any;
    (onAuthStateChangeMock as any).mockImplementation((callback) => {
      authCallback = callback;
      return { data: { subscription: { unsubscribe: vi.fn() } } };
    });

    render(<SessionExpiredHandler />);

    await authCallback('SIGNED_IN', { user: { email: 'seeker@gmail.com' } });
    sessionStorage.setItem('auth_explicit_signout', 'true');
    await authCallback('SIGNED_OUT', null);

    expect(toastErrorMock).not.toHaveBeenCalled();
    expect(navigateMock).not.toHaveBeenCalled();
    expect(sessionStorage.getItem('auth_explicit_signout')).toBeNull();
  });
});
