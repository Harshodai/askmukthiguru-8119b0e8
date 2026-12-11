import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { render, screen, fireEvent, waitFor, renderHook, act } from '@testing-library/react';
import React from 'react';
import { MemoryRouter, Route, Routes } from 'react-router-dom';

const mocks = vi.hoisted(() => ({
  isNativePlatform: vi.fn(() => false),
  checkPermissions: vi.fn(),
  requestPermissions: vi.fn(),
  register: vi.fn(),
  unregister: vi.fn(),
  addListener: vi.fn(),
  deviceGetInfo: vi.fn(),
  getSession: vi.fn(),
  getUser: vi.fn(),
  onAuthStateChange: vi.fn(),
  listFactors: vi.fn(),
  supabaseFrom: vi.fn(),
  toast: vi.fn(),
  navigate: vi.fn(),
}));

vi.mock('@capacitor/core', () => ({
  Capacitor: {
    isNativePlatform: mocks.isNativePlatform,
  },
}));

vi.mock('@capacitor/push-notifications', () => ({
  PushNotifications: {
    checkPermissions: mocks.checkPermissions,
    requestPermissions: mocks.requestPermissions,
    register: mocks.register,
    unregister: mocks.unregister,
    addListener: mocks.addListener,
  },
}));

vi.mock('@capacitor/device', () => ({
  Device: {
    getInfo: mocks.deviceGetInfo,
  },
}));

vi.mock('@/integrations/supabase/client', () => ({
  supabase: {
    auth: {
      getSession: mocks.getSession,
      getUser: mocks.getUser,
      onAuthStateChange: mocks.onAuthStateChange,
      mfa: {
        listFactors: mocks.listFactors,
      },
    },
    from: mocks.supabaseFrom,
  },
  isEmailAllowed: () => true,
}));

vi.mock('@/lib/backendUrl', () => ({
  BACKEND_URL: 'https://backend.test',
}));

vi.mock('@/hooks/use-toast', () => ({
  useToast: () => ({ toast: mocks.toast }),
}));

vi.mock('@/hooks/useRequireAuth', () => ({
  useRequireAuth: () => ({
    loading: false,
    user: {
      id: 'user-1',
      email: 'very.long.seeker.address+testing@example.com',
      user_metadata: { full_name: 'Maya' },
    },
  }),
}));

vi.mock('@/hooks/useDailyTeaching', () => ({
  useDailyTeaching: () => ({ teaching: null, loading: false }),
}));

vi.mock('@/components/layout/AppShell', () => ({
  AppShell: ({ children }: { children: React.ReactNode }) => <div data-testid="app-shell">{children}</div>,
}));

vi.mock('@/components/profile/NotesPanel', () => ({
  NotesPanel: () => <div data-testid="notes-panel">Notes</div>,
}));

vi.mock('@/components/kg/KGConceptMap', () => ({
  KGConceptMap: () => <div data-testid="kg-concept-map">Map</div>,
}));

vi.mock('@/hooks/useSpeechRecognition', () => ({
  useSpeechRecognition: () => ({
    isListening: false,
    transcript: '',
    interimTranscript: '',
    isSupported: false,
    startListening: vi.fn(),
    stopListening: vi.fn(),
  }),
}));

vi.mock('@/lib/memoryApi', () => ({
  memoryApi: {
    list: vi.fn().mockResolvedValue({ memories: [], total: 0, page: 1, page_size: 50 }),
    listCanonical: vi.fn().mockResolvedValue({ memories: [], total: 0, page: 1, page_size: 50 }),
    getCore: vi.fn().mockResolvedValue(null),
    getSummaries: vi.fn().mockResolvedValue([]),
    getConversations: vi.fn().mockResolvedValue([]),
    getPersona: vi.fn().mockResolvedValue({ content: '', updated_at: '' }),
    getSkills: vi.fn().mockResolvedValue([]),
    getConsent: vi.fn().mockResolvedValue(false),
    hasConsent: vi.fn().mockResolvedValue(false),
    recordConsent: vi.fn().mockResolvedValue(undefined),
    deleteAll: vi.fn().mockResolvedValue(undefined),
    forgetAllReflections: vi.fn().mockResolvedValue(undefined),
    setCore: vi.fn().mockResolvedValue(null),
    getDashboard: vi.fn().mockResolvedValue(null),
    dream: vi.fn(),
    reflect: vi.fn().mockResolvedValue({ status: 'ok' }),
  },
  MemoryApiError: class extends Error {},
}));

import { JourneyOverview } from '@/components/profile/JourneyOverview';
import { ProfileStatTiles } from '@/components/profile/ProfileStatTiles';
import { StreakMilestoneCard } from '@/components/profile/StreakMilestoneCard';
import { FamiliarityProgressWheel } from '@/components/profile/FamiliarityProgressWheel';
import { MemoryManager } from '@/components/profile/MemoryManager';
import { PreferencesCard } from '@/components/profile/settings/PreferencesCard';
import ProfilePage from '@/pages/ProfilePage';
import { useWebPush } from '@/hooks/useWebPush';
import {
  PUSH_DEVICE_STORAGE_KEY,
  PUSH_NATIVE_OPT_OUT_KEY,
  PushNotificationsManager,
  requestNativePushOptIn,
  unregisterNativePush,
} from '@/components/common/PushNotificationsManager';
import {
  fireTestReminder,
  requestNotificationPermission,
  useMeditationReminder,
} from '@/hooks/useMeditationReminder';
import { createDefaultProfile } from '@/lib/profileStorage';
import type { MeditationStats } from '@/lib/meditationStorage';
import type { Conversation } from '@/lib/chatStorage';

const sampleStats: MeditationStats = {
  totalSessions: 12,
  totalMinutes: 180,
  totalCycles: 40,
  streakDays: 5,
  longestStreakDays: 9,
  lastSessionDate: new Date(),
};

const sampleConversations = [
  { id: 'c1', preview: 'What is the beautiful state?', updatedAt: new Date() },
] as unknown as Conversation[];

const installNotificationMock = (
  permission: NotificationPermission,
  requestImpl?: () => Promise<NotificationPermission>,
) => {
  const ctor = vi.fn() as unknown as typeof Notification & ReturnType<typeof vi.fn>;
  Object.defineProperty(ctor, 'permission', {
    configurable: true,
    get: () => permission,
  });
  (ctor as unknown as { requestPermission: () => Promise<NotificationPermission> }).requestPermission =
    requestImpl ?? vi.fn().mockResolvedValue(permission);
  Object.defineProperty(window, 'Notification', {
    configurable: true,
    writable: true,
    value: ctor,
  });
  Object.defineProperty(globalThis, 'Notification', {
    configurable: true,
    writable: true,
    value: ctor,
  });
  return ctor;
};

const removeNotificationApi = () => {
  Reflect.deleteProperty(window, 'Notification');
  Reflect.deleteProperty(globalThis, 'Notification');
};

const setupWebPushBrowserMocks = ({
  existingSub = null as null | {
    endpoint: string;
    unsubscribe: ReturnType<typeof vi.fn>;
    toJSON: () => { keys?: { p256dh?: string; auth?: string } };
    getKey: (k: string) => ArrayBuffer | null;
  },
  subscribeResult,
}: {
  existingSub?: null | {
    endpoint: string;
    unsubscribe: ReturnType<typeof vi.fn>;
    toJSON: () => { keys?: { p256dh?: string; auth?: string } };
    getKey: (k: string) => ArrayBuffer | null;
  };
  subscribeResult?: {
    endpoint: string;
    unsubscribe: ReturnType<typeof vi.fn>;
    toJSON: () => { keys?: { p256dh?: string; auth?: string } };
    getKey: (k: string) => ArrayBuffer | null;
  };
} = {}) => {
  let activeSub = existingSub;
  const subUnsubscribe = vi.fn().mockImplementation(async () => {
    activeSub = null;
    return true;
  });
  const createdSub = subscribeResult ?? {
    endpoint: 'https://push.example/sub-1',
    unsubscribe: subUnsubscribe,
    toJSON: () => ({ keys: { p256dh: 'p256-key', auth: 'auth-key' } }),
    getKey: () => null,
  };
  const pushManagerSubscribe = vi.fn().mockImplementation(async () => {
    activeSub = createdSub;
    return createdSub;
  });
  const pushManagerGetSubscription = vi.fn().mockImplementation(async () => activeSub);
  const reg = {
    pushManager: {
      getSubscription: pushManagerGetSubscription,
      subscribe: pushManagerSubscribe,
    },
  };
  const getRegistration = vi.fn().mockResolvedValue(reg);
  const register = vi.fn().mockResolvedValue(reg);

  Object.defineProperty(window, 'PushManager', {
    configurable: true,
    writable: true,
    value: function PushManager() {},
  });
  Object.defineProperty(navigator, 'serviceWorker', {
    configurable: true,
    writable: true,
    value: {
      getRegistration,
      register,
    },
  });

  return {
    reg,
    getRegistration,
    register,
    pushManagerGetSubscription,
    pushManagerSubscribe,
    subscribeResult: createdSub,
  };
};

describe('Profile Hierarchy, Narrow-Screen Layout & Transparency (Items 6 & 10)', () => {
  beforeEach(() => {
    localStorage.clear();
    sessionStorage.clear();
    vi.clearAllMocks();
    mocks.isNativePlatform.mockReturnValue(false);
    mocks.getSession.mockResolvedValue({ data: { session: null }, error: null });
    mocks.getUser.mockResolvedValue({ data: { user: null }, error: null });
    mocks.onAuthStateChange.mockReturnValue({ data: { subscription: { unsubscribe: vi.fn() } } });
    mocks.listFactors.mockResolvedValue({ data: { totp: [], phone: [] }, error: null });
  });

  afterEach(() => {
    vi.unstubAllEnvs();
    vi.unstubAllGlobals();
    removeNotificationApi();
  });

  it('orders JourneyOverview with next step, recent activity, practice metrics, milestones, familiarity, and discovery', () => {
    render(
      <MemoryRouter>
        <JourneyOverview
          familiarityLevel="seeker"
          stats={sampleStats}
          sessions={[]}
          conversations={sampleConversations}
          personalInsights={[{ kind: 'rhythm', text: 'Steady practice this week.', weight: 1 }]}
          dailyWisdom={null}
          onNavigate={vi.fn()}
          onContinueChat={vi.fn()}
          onPractice={vi.fn()}
          onKnowledgeGraph={vi.fn()}
        />
      </MemoryRouter>,
    );

    const nextStep = screen.getByText('Your next step');
    const recentActivity = screen.getByText('Recent activity');
    const practiceRhythm = screen.getByText('Sacred Sadhana Rhythm');
    const milestones = screen.getByText('Practice Milestones & Sacred Badges');
    const familiarity = screen.getByText('Seeker (Sadhaka)');
    const learningPaths = screen.getByRole('link', { name: /guided learning paths/i });
    const wisdomMap = screen.getByText('Living Wisdom Map');

    const follows = (a: HTMLElement, b: HTMLElement) =>
      Boolean(a.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING);

    expect(follows(nextStep, recentActivity)).toBe(true);
    expect(follows(recentActivity, practiceRhythm)).toBe(true);
    expect(follows(practiceRhythm, milestones)).toBe(true);
    expect(follows(milestones, familiarity)).toBe(true);
    expect(follows(familiarity, learningPaths)).toBe(true);
    expect(learningPaths).toHaveAttribute('href', '/learning-paths');
    expect(follows(learningPaths, wisdomMap)).toBe(true);

    // Practice summary still carries all stat metrics.
    expect(screen.getByText('12')).toBeInTheDocument();
    expect(screen.getByText('180')).toBeInTheDocument();
    expect(screen.getByText('40')).toBeInTheDocument();

  });

  it('supports compact Practice summary and narrow-screen wrapping across ProfileStatTiles, StreakMilestoneCard, FamiliarityProgressWheel, and ProfilePage', async () => {
    const { container } = render(
      <MemoryRouter initialEntries={['/profile?tab=journey']}>
        <Routes>
          <Route path="/profile" element={<ProfilePage />} />
        </Routes>
      </MemoryRouter>,
    );

    await waitFor(() => {
      expect(screen.getByText('very.long.seeker.address+testing@example.com')).toBeInTheDocument();
    });

    // TabsList uses 2 columns on mobile phones (390px) expanding to 4 columns on sm+
    const tabsList = screen.getByRole('tablist', { name: /navigate/i });
    expect(tabsList.className).toContain('grid-cols-2');
    expect(tabsList.className).toContain('sm:grid-cols-4');

    // Tab triggers keep >=44px tap targets and allow wrapping instead of truncation
    const tabs = screen.getAllByRole('tab');
    expect(tabs.length).toBe(4);
    for (const tab of tabs) {
      expect(tab.className).toContain('min-h-[44px]');
    }

    // Hero email wraps cleanly instead of hard truncate cutoff
    const subtitle = screen.getByText('very.long.seeker.address+testing@example.com');
    expect(subtitle.className).not.toContain('truncate');
    expect(subtitle.className).toContain('break-words');

    // The compact photo control preserves a 44px pseudo-element touch target
    // without covering the avatar on narrow screens.
    const photoButton = screen.getByTestId('profile-photo-button');
    expect(photoButton.className).toContain('h-8');
    expect(photoButton.className).toContain('before:-inset-1.5');

    // Personalise tab includes local vs cloud and verbatim-quote transparency
    const personaliseTab = screen.getByRole('tab', { name: /Personalise/i });
    fireEvent.pointerDown(personaliseTab, { button: 0, pointerId: 1 });
    fireEvent.click(personaliseTab);
    fireEvent.keyDown(personaliseTab, { key: 'Enter' });

    await waitFor(() => {
      expect(screen.getByText(/Local vs\. cloud saving:/i)).toBeInTheDocument();
    });
    expect(screen.getByText(/teachers' quotes always stay word for word/i)).toBeInTheDocument();

    // Standalone narrow-screen structure checks
    const statTiles = render(<ProfileStatTiles stats={sampleStats} sessions={[]} compact />);
    expect(statTiles.getByText('12')).toBeInTheDocument();
    expect(statTiles.getByText('180')).toBeInTheDocument();
    expect(statTiles.getByText('40')).toBeInTheDocument();

    const milestoneRender = render(<StreakMilestoneCard currentStreak={4} longestStreak={9} />);
    const gridEl = milestoneRender.container.querySelector('.grid.grid-cols-2');
    expect(gridEl?.className).toContain('sm:grid-cols-3');
    expect(gridEl?.className).toContain('lg:grid-cols-6');

    const wheelRender = render(<FamiliarityProgressWheel level="practitioner" />);
    expect(wheelRender.getByRole('button', { name: /Sanskrit Lexicon/i }).className).toContain('min-h-[44px]');
    expect(container).toBeTruthy();
  });

  it('displays clear consent, storage, and verbatim-teaching transparency in MemoryManager', async () => {
    render(<MemoryManager />);

    await waitFor(() => {
      expect(
        screen.getByText(/What is saved, how consent works, and how teachings stay accurate/i),
      ).toBeInTheDocument();
    });

    expect(
      screen.getByText(/recorded teacher quotes always stay word-for-word and source-linked/i),
    ).toBeInTheDocument();
  });
});

describe('Meditation Reminders & PreferencesCard Notification Controls (Item 9)', () => {
  beforeEach(() => {
    localStorage.clear();
    vi.clearAllMocks();
    mocks.isNativePlatform.mockReturnValue(false);
    mocks.getSession.mockResolvedValue({ data: { session: null }, error: null });
    removeNotificationApi();
  });

  afterEach(() => {
    vi.unstubAllEnvs();
    vi.unstubAllGlobals();
    removeNotificationApi();
  });

  it('fixes PreferencesCard permission check: never flips meditationReminders ON when denied, default, or unsupported', async () => {
    const patch = vi.fn();
    const applyThemeNow = vi.fn();
    const form = createDefaultProfile();

    // 1. Denied
    installNotificationMock('denied');
    const { rerender } = render(
      <PreferencesCard form={form} patch={patch} applyThemeNow={applyThemeNow} />,
    );
    const reminderSwitch = screen.getByRole('switch', { name: /Enable in-tab meditation reminders/i });
    fireEvent.click(reminderSwitch);
    await waitFor(() => {
      expect(mocks.toast).toHaveBeenCalledWith(
        expect.objectContaining({ variant: 'destructive', title: 'Permissions required' }),
      );
    });
    expect(patch).not.toHaveBeenCalledWith('meditationReminders', true);

    // 2. Default (user dismissed prompt)
    vi.clearAllMocks();
    installNotificationMock('default', vi.fn().mockResolvedValue('default'));
    rerender(<PreferencesCard form={form} patch={patch} applyThemeNow={applyThemeNow} />);
    fireEvent.click(screen.getByRole('switch', { name: /Enable in-tab meditation reminders/i }));
    await waitFor(() => {
      expect(mocks.toast).toHaveBeenCalledWith(
        expect.objectContaining({ variant: 'destructive' }),
      );
    });
    expect(patch).not.toHaveBeenCalledWith('meditationReminders', true);

    // 3. Unsupported (Notification undefined)
    vi.clearAllMocks();
    removeNotificationApi();
    rerender(<PreferencesCard form={form} patch={patch} applyThemeNow={applyThemeNow} />);
    fireEvent.click(screen.getByRole('switch', { name: /Enable in-tab meditation reminders/i }));
    await waitFor(() => {
      expect(mocks.toast).toHaveBeenCalledWith(
        expect.objectContaining({
          variant: 'destructive',
          title: 'Browser notifications unavailable',
        }),
      );
    });
    expect(patch).not.toHaveBeenCalledWith('meditationReminders', true);

    // 4. Granted -> flips ON cleanly
    vi.clearAllMocks();
    installNotificationMock('granted');
    rerender(<PreferencesCard form={form} patch={patch} applyThemeNow={applyThemeNow} />);
    fireEvent.click(screen.getByRole('switch', { name: /Enable in-tab meditation reminders/i }));
    await waitFor(() => {
      expect(patch).toHaveBeenCalledWith('meditationReminders', true);
    });
  });

  it('keeps useMeditationReminder exports working, handles unsupported Notification, and navigates to /practices without reload', async () => {
    expect(typeof fireTestReminder).toBe('function');

    // Missing Notification returns 'unsupported'
    removeNotificationApi();
    const res = await requestNotificationPermission();
    expect(res).toBe('unsupported');

    const notifInstance = { onclick: null as null | (() => void), close: vi.fn() };
    const NotificationSpy = vi.fn(function NotificationMock() {
      return notifInstance;
    }) as unknown as typeof Notification & ReturnType<typeof vi.fn>;
    Object.defineProperty(NotificationSpy, 'permission', {
      configurable: true,
      get: () => 'granted',
    });
    Object.defineProperty(window, 'Notification', {
      configurable: true,
      writable: true,
      value: NotificationSpy,
    });
    Object.defineProperty(globalThis, 'Notification', {
      configurable: true,
      writable: true,
      value: NotificationSpy,
    });

    const focusSpy = vi.spyOn(window, 'focus').mockImplementation(() => {});
    const pushStateSpy = vi.spyOn(window.history, 'pushState');

    const TestReminderHost = () => {
      useMeditationReminder();
      return null;
    };

    const profileWithReminder = {
      ...createDefaultProfile(),
      meditationReminders: true,
      reminderTimeMinutes: 0,
    };
    localStorage.setItem('askmukthiguru_profile', JSON.stringify(profileWithReminder));

    await act(async () => {
      render(<TestReminderHost />);
    });

    await waitFor(() => {
      expect(NotificationSpy).toHaveBeenCalledTimes(1);
    });
    expect(typeof notifInstance.onclick).toBe('function');

    notifInstance.onclick?.();
    expect(focusSpy).toHaveBeenCalled();
    expect(pushStateSpy).toHaveBeenCalledWith(null, '', '/practices');
    expect(notifInstance.close).toHaveBeenCalled();
  });

  it('clearly separates In-tab reminders from Background Web Push and wires subscribe/unsubscribe in PreferencesCard', async () => {
    vi.stubEnv('VITE_VAPID_PUBLIC_KEY', 'BEl62iUYgUivxIkv69yViEuiBIa-Ib9-SkvMeAtA3LFgDzkrxZJjSgSnfckjBJuBkr3qBUYIHBQFLXYp5Nksh8');
    installNotificationMock('granted');
    setupWebPushBrowserMocks();
    mocks.getSession.mockResolvedValue({
      data: { session: { user: { id: 'user-1' } } },
      error: null,
    });

    const upsertMock = vi.fn().mockResolvedValue({ error: null });
    const deleteEqUserMock = vi.fn().mockResolvedValue({ error: null });
    const deleteEqEndpointMock = vi.fn().mockReturnValue({ eq: deleteEqUserMock });
    mocks.supabaseFrom.mockReturnValue({
      upsert: upsertMock,
      delete: () => ({ eq: deleteEqEndpointMock }),
    });

    const patch = vi.fn();
    render(
      <PreferencesCard
        form={createDefaultProfile()}
        patch={patch}
        applyThemeNow={vi.fn()}
      />,
    );

    expect(screen.getByText('In-tab meditation reminders')).toBeInTheDocument();
    expect(screen.getByText('Background Web Push (daily teachings)')).toBeInTheDocument();

    const enableBtn = await screen.findByRole('button', { name: /Enable Background Web Push/i });
    fireEvent.click(enableBtn);

    await waitFor(() => {
      expect(upsertMock).toHaveBeenCalledTimes(1);
      expect(screen.getByRole('button', { name: /Unsubscribe from Web Push/i })).toBeInTheDocument();
    });

    fireEvent.click(screen.getByRole('button', { name: /Unsubscribe from Web Push/i }));

    await waitFor(() => {
      expect(deleteEqEndpointMock).toHaveBeenCalledWith('endpoint', 'https://push.example/sub-1');
      expect(deleteEqUserMock).toHaveBeenCalledWith('user_id', 'user-1');
      expect(screen.getByRole('button', { name: /Enable Background Web Push/i })).toBeInTheDocument();
    });
  });

  it('exposes explicit native push opt-in and opt-out in PreferencesCard when running on Capacitor native', async () => {
    mocks.isNativePlatform.mockReturnValue(true);
    mocks.checkPermissions
      .mockResolvedValueOnce({ receive: 'prompt' })
      .mockResolvedValueOnce({ receive: 'prompt' })
      .mockResolvedValueOnce({ receive: 'granted' })
      .mockResolvedValue({ receive: 'granted' });
    mocks.requestPermissions.mockResolvedValue({ receive: 'granted' });
    mocks.deviceGetInfo.mockResolvedValue({ platform: 'ios' });
    mocks.getSession.mockResolvedValue({
      data: { session: { access_token: 'tok-123', user: { id: 'user-1' } } },
      error: null,
    });

    let regCb: ((t: { value: string }) => void) | null = null;
    mocks.addListener.mockImplementation(async (eventName: string, cb: (payload: unknown) => void) => {
      if (eventName === 'registration') {
        regCb = cb as (t: { value: string }) => void;
      }
      return { remove: vi.fn() };
    });
    mocks.register.mockImplementation(async () => {
      regCb?.({ value: 'apns-native-token-1234567890' });
    });
    mocks.unregister.mockResolvedValue(undefined);
    vi.stubGlobal(
      'fetch',
      vi.fn().mockResolvedValue(new Response(JSON.stringify({ ok: true }), { status: 200 })),
    );

    render(
      <PreferencesCard
        form={createDefaultProfile()}
        patch={vi.fn()}
        applyThemeNow={vi.fn()}
      />,
    );

    expect(screen.getByText('Device push notifications (daily teachings)')).toBeInTheDocument();

    const enableBtn = await screen.findByRole('button', { name: /Enable device push/i });
    fireEvent.click(enableBtn);

    await waitFor(() => {
      expect(screen.getByRole('button', { name: /Disable device push/i })).toBeInTheDocument();
    });

    fireEvent.click(screen.getByRole('button', { name: /Disable device push/i }));

    await waitFor(() => {
      expect(screen.getByRole('button', { name: /Enable device push/i })).toBeInTheDocument();
    });
  });
});

describe('useWebPush Truthful Subscription & Rollback Behavior (Item 9)', () => {
  beforeEach(() => {
    localStorage.clear();
    vi.clearAllMocks();
    removeNotificationApi();
  });

  afterEach(() => {
    vi.unstubAllEnvs();
    vi.unstubAllGlobals();
    removeNotificationApi();
  });

  it('refuses to call pushManager.subscribe when VAPID_PUBLIC_KEY is missing', async () => {
    vi.stubEnv('VITE_VAPID_PUBLIC_KEY', '');
    installNotificationMock('granted');
    const browser = setupWebPushBrowserMocks();
    mocks.getSession.mockResolvedValue({
      data: { session: { user: { id: 'user-1' } } },
      error: null,
    });

    const { result } = renderHook(() => useWebPush());
    await waitFor(() => {
      expect(result.current.supported).toBe(true);
    });
    expect(result.current.vapidConfigured).toBe(false);

    let ok = true;
    await act(async () => {
      ok = await result.current.subscribe();
    });

    expect(ok).toBe(false);
    expect(result.current.subscribed).toBe(false);
    expect(result.current.error).toBe('vapid_key_missing');
    expect(browser.pushManagerSubscribe).not.toHaveBeenCalled();
  });

  it('checks supabase.auth.getSession() BEFORE pushManager.subscribe() to avoid orphan subscriptions when logged out', async () => {
    vi.stubEnv('VITE_VAPID_PUBLIC_KEY', 'BEl62iUYgUivxIkv69yViEuiBIa-Ib9-SkvMeAtA3LFgDzkrxZJjSgSnfckjBJuBkr3qBUYIHBQFLXYp5Nksh8');
    installNotificationMock('granted');
    const browser = setupWebPushBrowserMocks();
    mocks.getSession.mockResolvedValue({
      data: { session: null },
      error: null,
    });

    const { result } = renderHook(() => useWebPush());
    await waitFor(() => {
      expect(result.current.supported).toBe(true);
    });

    let ok = true;
    await act(async () => {
      ok = await result.current.subscribe();
    });

    expect(ok).toBe(false);
    expect(result.current.subscribed).toBe(false);
    expect(result.current.error).toBe('not_authenticated');
    expect(browser.pushManagerSubscribe).not.toHaveBeenCalled();
  });

  it('rolls back browser subscription and returns false with subscription_save_failed when Supabase upsert returns an error', async () => {
    vi.stubEnv('VITE_VAPID_PUBLIC_KEY', 'BEl62iUYgUivxIkv69yViEuiBIa-Ib9-SkvMeAtA3LFgDzkrxZJjSgSnfckjBJuBkr3qBUYIHBQFLXYp5Nksh8');
    installNotificationMock('granted');
    const browser = setupWebPushBrowserMocks();
    mocks.getSession.mockResolvedValue({
      data: { session: { user: { id: 'user-1' } } },
      error: null,
    });
    mocks.supabaseFrom.mockReturnValue({
      upsert: vi.fn().mockResolvedValue({ error: { message: 'db write blocked' } }),
    });

    const { result } = renderHook(() => useWebPush());
    await waitFor(() => {
      expect(result.current.supported).toBe(true);
    });

    let ok = true;
    await act(async () => {
      ok = await result.current.subscribe();
    });

    expect(ok).toBe(false);
    expect(result.current.subscribed).toBe(false);
    expect(result.current.error).toBe('subscription_save_failed');
    expect(browser.subscribeResult.unsubscribe).toHaveBeenCalledTimes(1);
  });

  it('scopes unsubscribe delete to user_id and returns false on DB delete failure without fabricating success', async () => {
    vi.stubEnv('VITE_VAPID_PUBLIC_KEY', 'BEl62iUYgUivxIkv69yViEuiBIa-Ib9-SkvMeAtA3LFgDzkrxZJjSgSnfckjBJuBkr3qBUYIHBQFLXYp5Nksh8');
    installNotificationMock('granted');
    const existingSub = {
      endpoint: 'https://push.example/existing',
      unsubscribe: vi.fn().mockResolvedValue(true),
      toJSON: () => ({}),
      getKey: () => null,
    };
    setupWebPushBrowserMocks({ existingSub });
    mocks.getSession.mockResolvedValue({
      data: { session: { user: { id: 'user-42' } } },
      error: null,
    });

    const eqUserFail = vi.fn().mockResolvedValue({ error: { message: 'delete failed' } });
    const eqEndpoint = vi.fn().mockReturnValue({ eq: eqUserFail });
    mocks.supabaseFrom.mockReturnValue({
      delete: () => ({ eq: eqEndpoint }),
    });

    const { result } = renderHook(() => useWebPush());
    await waitFor(() => {
      expect(result.current.subscribed).toBe(true);
    });

    let ok = true;
    await act(async () => {
      ok = await result.current.unsubscribe();
    });

    expect(ok).toBe(false);
    expect(result.current.error).toBe('subscription_delete_failed');
    expect(result.current.subscribed).toBe(true);
    expect(eqEndpoint).toHaveBeenCalledWith('endpoint', 'https://push.example/existing');
    expect(eqUserFail).toHaveBeenCalledWith('user_id', 'user-42');
    expect(existingSub.unsubscribe).not.toHaveBeenCalled();
  });

  it('never reports subscribed=true when Notification.permission is denied even if browser has an old subscription', async () => {
    vi.stubEnv('VITE_VAPID_PUBLIC_KEY', 'BEl62iUYgUivxIkv69yViEuiBIa-Ib9-SkvMeAtA3LFgDzkrxZJjSgSnfckjBJuBkr3qBUYIHBQFLXYp5Nksh8');
    installNotificationMock('denied');
    setupWebPushBrowserMocks({
      existingSub: {
        endpoint: 'https://push.example/stale',
        unsubscribe: vi.fn().mockResolvedValue(true),
        toJSON: () => ({}),
        getKey: () => null,
      },
    });

    const { result } = renderHook(() => useWebPush());
    await waitFor(() => {
      expect(result.current.permission).toBe('denied');
    });
    expect(result.current.subscribed).toBe(false);
  });

  it('unsubscribes local browser PushManager when signed out without failing on RLS delete', async () => {
    vi.stubEnv('VITE_VAPID_PUBLIC_KEY', 'BEl62iUYgUivxIkv69yViEuiBIa-Ib9-SkvMeAtA3LFgDzkrxZJjSgSnfckjBJuBkr3qBUYIHBQFLXYp5Nksh8');
    installNotificationMock('granted');
    const existingSub = {
      endpoint: 'https://push.example/signed-out',
      unsubscribe: vi.fn().mockResolvedValue(true),
      toJSON: () => ({}),
      getKey: () => null,
    };
    setupWebPushBrowserMocks({ existingSub });
    mocks.getSession.mockResolvedValue({ data: { session: null }, error: null });

    const { result } = renderHook(() => useWebPush());
    await waitFor(() => {
      expect(result.current.subscribed).toBe(true);
    });

    let ok = false;
    await act(async () => {
      ok = await result.current.unsubscribe();
    });

    expect(ok).toBe(true);
    expect(result.current.subscribed).toBe(false);
    expect(mocks.supabaseFrom).not.toHaveBeenCalled();
    expect(existingSub.unsubscribe).toHaveBeenCalledTimes(1);
  });

  it('exposes latest error synchronously via getLastError() immediately after failed subscribe()', async () => {
    vi.stubEnv('VITE_VAPID_PUBLIC_KEY', 'BEl62iUYgUivxIkv69yViEuiBIa-Ib9-SkvMeAtA3LFgDzkrxZJjSgSnfckjBJuBkr3qBUYIHBQFLXYp5Nksh8');
    installNotificationMock('granted');
    setupWebPushBrowserMocks();
    mocks.getSession.mockResolvedValue({ data: { session: null }, error: null });

    const { result } = renderHook(() => useWebPush());
    await waitFor(() => {
      expect(result.current.supported).toBe(true);
    });

    let ok = true;
    let latestErr: string | null = null;
    await act(async () => {
      ok = await result.current.subscribe();
      latestErr = result.current.getLastError();
    });

    expect(ok).toBe(false);
    expect(latestErr).toBe('not_authenticated');
  });
});

describe('PushNotificationsManager Non-Prompting Mount & Explicit Native Opt-In/Out (Item 9)', () => {
  beforeEach(() => {
    localStorage.clear();
    vi.clearAllMocks();
    mocks.isNativePlatform.mockReturnValue(true);
    mocks.deviceGetInfo.mockResolvedValue({ platform: 'android' });
    mocks.getSession.mockResolvedValue({
      data: { session: { access_token: 'native-jwt', user: { id: 'user-1' } } },
      error: null,
    });
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it('does NOT call requestPermissions() on mount when permission is prompt; only calls checkPermissions()', async () => {
    mocks.checkPermissions.mockResolvedValue({ receive: 'prompt' });

    render(
      <MemoryRouter>
        <PushNotificationsManager />
      </MemoryRouter>,
    );

    await waitFor(() => {
      expect(mocks.checkPermissions).toHaveBeenCalledTimes(1);
    });
    expect(mocks.requestPermissions).not.toHaveBeenCalled();
    expect(mocks.register).not.toHaveBeenCalled();
  });

  it('registers on mount when permission is already granted and tracks refreshed tokens rather than suppressing them', async () => {
    mocks.checkPermissions.mockResolvedValue({ receive: 'granted' });
    let regCallback: ((token: { value: string }) => void) | null = null;
    mocks.addListener.mockImplementation(async (eventName: string, cb: (payload: unknown) => void) => {
      if (eventName === 'registration') {
        regCallback = cb as (token: { value: string }) => void;
      }
      return { remove: vi.fn() };
    });
    mocks.register.mockResolvedValue(undefined);
    const fetchMock = vi.fn().mockResolvedValue(new Response(JSON.stringify({ ok: true }), { status: 200 }));
    vi.stubGlobal('fetch', fetchMock);

    render(
      <MemoryRouter>
        <PushNotificationsManager />
      </MemoryRouter>,
    );

    await waitFor(() => {
      expect(mocks.register).toHaveBeenCalledTimes(1);
      expect(regCallback).not.toBeNull();
    });

    await act(async () => {
      regCallback?.({ value: 'fcm-token-first-123456' });
    });

    await waitFor(() => {
      expect(fetchMock).toHaveBeenCalledTimes(1);
    });
    expect(JSON.parse(localStorage.getItem(PUSH_DEVICE_STORAGE_KEY) || '{}').token).toBe('fcm-token-first-123456');

    // Token refreshes -> must NOT be suppressed by a sticky boolean
    await act(async () => {
      regCallback?.({ value: 'fcm-token-refreshed-999' });
    });

    await waitFor(() => {
      expect(fetchMock).toHaveBeenCalledTimes(2);
    });
    expect(JSON.parse(localStorage.getItem(PUSH_DEVICE_STORAGE_KEY) || '{}').token).toBe('fcm-token-refreshed-999');
  });

  it('requestNativePushOptIn checks res.ok and unregisterNativePush handles server failures honestly', async () => {
    mocks.checkPermissions.mockResolvedValue({ receive: 'prompt' });
    mocks.requestPermissions.mockResolvedValue({ receive: 'granted' });
    let regCallback: ((token: { value: string }) => void) | null = null;
    mocks.addListener.mockImplementation(async (eventName: string, cb: (payload: unknown) => void) => {
      if (eventName === 'registration') {
        regCallback = cb as (token: { value: string }) => void;
      }
      return { remove: vi.fn() };
    });
    mocks.register.mockImplementation(async () => {
      regCallback?.({ value: 'fcm-token-optin-123456' });
    });
    mocks.unregister.mockResolvedValue(undefined);

    const fetchMock = vi
      .fn()
      // 1st opt-in fails server registration
      .mockResolvedValueOnce(new Response('Server error', { status: 500 }))
      // 2nd opt-in succeeds
      .mockResolvedValueOnce(new Response(JSON.stringify({ ok: true }), { status: 200 }))
      // unregister fails server-side
      .mockResolvedValueOnce(new Response('Unregister failed', { status: 500 }))
      // unregister succeeds
      .mockResolvedValueOnce(new Response(JSON.stringify({ ok: true }), { status: 200 }));
    vi.stubGlobal('fetch', fetchMock);

    const failOptIn = await requestNativePushOptIn();
    expect(failOptIn).toEqual({ ok: false, permission: 'granted', error: 'register_failed' });
    expect(localStorage.getItem(PUSH_DEVICE_STORAGE_KEY)).toBeNull();

    const okOptIn = await requestNativePushOptIn();
    expect(okOptIn).toEqual({ ok: true, permission: 'granted' });
    expect(JSON.parse(localStorage.getItem(PUSH_DEVICE_STORAGE_KEY) || '{}').token).toBe('fcm-token-optin-123456');

    const failUnreg = await unregisterNativePush();
    expect(failUnreg).toEqual({ ok: false, error: 'unregister_failed' });
    expect(localStorage.getItem(PUSH_DEVICE_STORAGE_KEY)).not.toBeNull();
    expect(mocks.unregister).not.toHaveBeenCalled();

    const okUnreg = await unregisterNativePush();
    expect(okUnreg).toEqual({ ok: true });
    expect(localStorage.getItem(PUSH_DEVICE_STORAGE_KEY)).toBeNull();
    expect(localStorage.getItem(PUSH_NATIVE_OPT_OUT_KEY)).toBe('1');
    expect(mocks.unregister).toHaveBeenCalledTimes(1);
  });

  it('does NOT re-register native token after unregisterNativePush() while PushNotificationsManager is mounted', async () => {
    mocks.checkPermissions.mockResolvedValue({ receive: 'granted' });
    let regCallback: ((token: { value: string }) => void) | null = null;
    mocks.addListener.mockImplementation(async (eventName: string, cb: (payload: unknown) => void) => {
      if (eventName === 'registration') {
        regCallback = cb as (token: { value: string }) => void;
      }
      return { remove: vi.fn() };
    });
    mocks.register.mockImplementation(async () => {
      regCallback?.({ value: 'fcm-token-mounted-optout' });
    });
    mocks.unregister.mockResolvedValue(undefined);

    const fetchMock = vi
      .fn()
      .mockResolvedValue(new Response(JSON.stringify({ ok: true }), { status: 200 }));
    vi.stubGlobal('fetch', fetchMock);

    render(
      <MemoryRouter>
        <PushNotificationsManager />
      </MemoryRouter>,
    );

    await waitFor(() => {
      expect(fetchMock).toHaveBeenCalledTimes(1);
    });
    expect(localStorage.getItem(PUSH_DEVICE_STORAGE_KEY)).toContain('fcm-token-mounted-optout');

    const registerCallsBeforeOptOut = mocks.register.mock.calls.length;
    const postCallsBeforeOptOut = fetchMock.mock.calls.length;

    await act(async () => {
      const res = await unregisterNativePush();
      expect(res).toEqual({ ok: true });
    });

    // Give any async NATIVE_PUSH_CHANGED_EVENT listener a tick to settle
    await new Promise((r) => setTimeout(r, 40));

    expect(localStorage.getItem(PUSH_NATIVE_OPT_OUT_KEY)).toBe('1');
    expect(localStorage.getItem(PUSH_DEVICE_STORAGE_KEY)).toBeNull();
    expect(mocks.register.mock.calls.length).toBe(registerCallsBeforeOptOut);
    expect(fetchMock.mock.calls.length).toBe(postCallsBeforeOptOut + 1); // only DELETE unregister, no POST re-register
  });

  it('removes a native registration that was still being saved when the user opted out', async () => {
    mocks.checkPermissions.mockResolvedValue({ receive: 'granted' });
    mocks.addListener.mockImplementation(async (eventName, callback) => {
      if (eventName === 'registration') {
        mocks.register.mockImplementation(async () => callback({ value: 'pending-native-token' }));
      }
      return { remove: vi.fn() };
    });
    let completeRegistration!: (response: Response) => void;
    const registration = new Promise<Response>((resolve) => { completeRegistration = resolve; });
    const fetchMock = vi.fn().mockReturnValueOnce(registration)
      .mockResolvedValue(new Response('{}', { status: 200 }));
    vi.stubGlobal('fetch', fetchMock);

    render(<MemoryRouter><PushNotificationsManager /></MemoryRouter>);
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(1));
    await act(async () => {
      const removal = unregisterNativePush();
      expect(fetchMock).toHaveBeenCalledTimes(1);
      completeRegistration(new Response('{}', { status: 200 }));
      expect(await removal).toEqual({ ok: true });
    });
    expect(fetchMock).toHaveBeenCalledTimes(2);
    expect(fetchMock).toHaveBeenLastCalledWith(
      expect.stringContaining('/api/push/unregister'),
      expect.objectContaining({
        method: 'DELETE',
        body: JSON.stringify({ token: 'pending-native-token' }),
      }),
    );
    expect(localStorage.getItem(PUSH_DEVICE_STORAGE_KEY)).toBeNull();
  });

  it('keeps native push opted out for this session when saving the preference fails', async () => {
    mocks.checkPermissions.mockResolvedValue({ receive: 'granted' });
    let regCallback: ((token: { value: string }) => void) | null = null;
    mocks.addListener.mockImplementation(async (eventName: string, cb: (payload: unknown) => void) => {
      if (eventName === 'registration') regCallback = cb as (token: { value: string }) => void;
      return { remove: vi.fn() };
    });
    mocks.register.mockImplementation(async () => regCallback?.({ value: 'storage-failure-token' }));
    mocks.unregister.mockResolvedValue(undefined);
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response('{}', { status: 200 })));

    const view = render(<MemoryRouter><PushNotificationsManager /></MemoryRouter>);
    await waitFor(() => expect(mocks.register).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(localStorage.getItem(PUSH_DEVICE_STORAGE_KEY)).not.toBeNull());
    const setItem = vi.spyOn(Storage.prototype, 'setItem').mockImplementation(() => {
      throw new Error('storage unavailable');
    });
    await act(async () => expect(await unregisterNativePush()).toEqual({ ok: true }));
    view.unmount();
    render(<MemoryRouter><PushNotificationsManager /></MemoryRouter>);
    await act(async () => { await new Promise((resolve) => setTimeout(resolve, 40)); });
    expect(mocks.register).toHaveBeenCalledTimes(1);

    setItem.mockRestore();
    await act(async () => expect((await requestNativePushOptIn()).ok).toBe(true));
    expect(mocks.register.mock.calls.length).toBeGreaterThan(1);
  });
});
