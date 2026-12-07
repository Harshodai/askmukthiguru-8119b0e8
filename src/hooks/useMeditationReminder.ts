import { useEffect, useRef } from 'react';
import { Capacitor } from '@capacitor/core';
import { useProfile } from '@/hooks/useProfile';
import { useToast } from '@/hooks/use-toast';

const REMINDER_FIRED_KEY = 'askmukthiguru_reminder_last_fired';

export type NotificationPermissionResult = NotificationPermission | 'unsupported';

export const hasNotificationSupport = (): boolean =>
  typeof window !== 'undefined' &&
  'Notification' in window &&
  typeof Notification !== 'undefined';

export const getNotificationPermission = (): NotificationPermissionResult => {
  if (!hasNotificationSupport()) return 'unsupported';
  try {
    return Notification.permission;
  } catch {
    return 'unsupported';
  }
};

const navigateToPracticesWithoutReload = (): void => {
  if (typeof window === 'undefined') return;
  try {
    if (Capacitor.isNativePlatform()) {
      if (window.location.hash !== '#/practices') {
        window.location.hash = '#/practices';
      }
      return;
    }
    if (window.location.pathname !== '/practices') {
      window.history.pushState(null, '', '/practices');
      const popEvent =
        typeof PopStateEvent === 'function'
          ? new PopStateEvent('popstate')
          : new Event('popstate');
      window.dispatchEvent(popEvent);
    }
  } catch {
    if (window.location.pathname !== '/practices') {
      window.location.assign('/practices');
    }
  }
};

const todayKey = (): string => {
  const d = new Date();
  return `${d.getFullYear()}-${d.getMonth() + 1}-${d.getDate()}`;
};

const hasFiredToday = (): boolean => {
  try {
    return localStorage.getItem(REMINDER_FIRED_KEY) === todayKey();
  } catch {
    return false;
  }
};

const markFiredToday = (): void => {
  try {
    localStorage.setItem(REMINDER_FIRED_KEY, todayKey());
  } catch {
    /* ignore */
  }
};

/**
 * Mounted once at the root. While the tab is open, checks every 30 seconds
 * whether the configured reminder time has passed for today and if so,
 * fires an in-app toast and (if granted) a browser Notification.
 */
export const useMeditationReminder = () => {
  const { profile } = useProfile();
  const { toast } = useToast();
  const intervalRef = useRef<number | null>(null);

  useEffect(() => {
    if (!profile.meditationReminders) {
      if (intervalRef.current) {
        window.clearInterval(intervalRef.current);
        intervalRef.current = null;
      }
      return;
    }

    const tick = () => {
      if (hasFiredToday()) return;
      const now = new Date();
      const minutesNow = now.getHours() * 60 + now.getMinutes();
      if (minutesNow < profile.reminderTimeMinutes) return;

      markFiredToday();

      // In-app toast (always)
      toast({
        title: '🪔 Time to pause',
        description: 'Your daily meditation is calling. A few breaths can change the day.',
      });

      // Browser notification (if supported and permission granted)
      if (
        hasNotificationSupport() &&
        Notification.permission === 'granted'
      ) {
        try {
          const options = {
            body: 'Take a few minutes for Serene Mind or Soul Sync.',
            icon: '/favicon.png',
            tag: 'askmukthiguru-reminder',
            data: { url: '/practices', deep_link: '/practices' },
          };
          if ('serviceWorker' in navigator) {
            void navigator.serviceWorker.getRegistration('/push/').then(async (registration) => {
              const reg = registration ?? await navigator.serviceWorker.getRegistration('/');
              if (reg) await reg.showNotification('AskMukthiGuru — meditation reminder', options);
            }).catch(() => { /* in-app reminder still delivered */ });
            return;
          }
          const n = new Notification('AskMukthiGuru — meditation reminder', options);
          n.onclick = () => {
            window.focus();
            navigateToPracticesWithoutReload();
            n.close();
          };
        } catch {
          /* notifications unsupported */
        }
      }
    };

    // Run once immediately, then every 30s.
    tick();
    intervalRef.current = window.setInterval(tick, 30_000);
    return () => {
      if (intervalRef.current) {
        window.clearInterval(intervalRef.current);
        intervalRef.current = null;
      }
    };
  }, [profile.meditationReminders, profile.reminderTimeMinutes, toast]);
};

/**
 * Request the OS-level Notification permission.
 * Resolves to the current permission state or `'unsupported'`.
 */
export const requestNotificationPermission = async (): Promise<NotificationPermissionResult> => {
  if (!hasNotificationSupport()) return 'unsupported';
  try {
    if (Notification.permission === 'granted' || Notification.permission === 'denied') {
      return Notification.permission;
    }
    return await Notification.requestPermission();
  } catch {
    return 'denied';
  }
};

/**
 * Fire a one-off test notification + toast so users can preview reminders.
 */
export const fireTestReminder = async (
  toast: ReturnType<typeof useToast>['toast'],
): Promise<boolean> => {
  toast({
    title: '🪔 Test reminder',
    description: 'This is how your daily meditation reminder will appear.',
  });
  if (
    hasNotificationSupport() &&
    Notification.permission === 'granted'
  ) {
    try {
      // Mobile browsers require service-worker notifications.
      const registration = 'serviceWorker' in navigator
        ? await navigator.serviceWorker.getRegistration('/push/') ?? await navigator.serviceWorker.getRegistration('/')
        : undefined;
      if (registration) {
        await registration.showNotification('AskMukthiGuru — test reminder', {
          body: 'Daily meditation reminders look like this.',
          icon: '/favicon.png',
          data: { url: '/practices', deep_link: '/practices' },
        });
        return true;
      }
      new Notification('AskMukthiGuru — test reminder', {
        body: 'Daily meditation reminders look like this.',
        icon: '/favicon.ico',
      });
      return true;
    } catch {
      toast({ title: 'Notification not sent', description: 'Check notification permissions for this device.', variant: 'destructive' });
    }
  }
  return false;
};
