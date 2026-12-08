import { useCallback, useEffect, useRef } from 'react';
import { Capacitor, type PermissionState } from '@capacitor/core';
import { PushNotifications, Token, PushNotificationSchema, ActionPerformed } from '@capacitor/push-notifications';
import { Device } from '@capacitor/device';
import { toast } from 'sonner';
import { useNavigate } from 'react-router-dom';
import { supabase } from '@/integrations/supabase/client';
import { BACKEND_URL } from '@/lib/backendUrl';

const TAG = '[PushNotificationsManager]';
// Read by SessionExpiredHandler's signOut chokepoint so logout can deactivate
// this device's token server-side (OH-P1-02 follow-up) — the backend
// /push/unregister endpoint needs the token, which otherwise only ever lives
// inside the Capacitor plugin's registration callback.
export const PUSH_DEVICE_STORAGE_KEY = 'mg_push_device';
export const PUSH_NATIVE_OPT_OUT_KEY = 'mg_push_native_opt_out';
const NATIVE_PUSH_CHANGED_EVENT = 'askmukthiguru:native_push_changed';
// Mirrors public/push-sw.js's allowlist — deep_link is attacker-controllable
// if the FCM/APNs sender is ever compromised or misconfigured. (OH-P1-06, 2026-08-24)
const SAFE_DEEP_LINK = /^\/(chat|practices|profile|notebooks|knowledge-graph)(\/[a-zA-Z0-9_-]*)?$/;
const sanitizeDeepLink = (url: unknown): string =>
  typeof url === 'string' && SAFE_DEEP_LINK.test(url) ? url : '/chat';

interface StoredNativeDevice {
  platform: string;
  token: string;
}

const readStoredNativeDevice = (): StoredNativeDevice | null => {
  try {
    const raw = localStorage.getItem(PUSH_DEVICE_STORAGE_KEY);
    if (!raw) return null;
    const parsed = JSON.parse(raw) as Partial<StoredNativeDevice>;
    if (typeof parsed.token === 'string' && parsed.token.length > 0) {
      return {
        platform: typeof parsed.platform === 'string' ? parsed.platform : 'android',
        token: parsed.token,
      };
    }
  } catch {
    /* storage may be unavailable */
  }
  return null;
};

const writeStoredNativeDevice = (device: StoredNativeDevice): void => {
  try {
    localStorage.setItem(PUSH_DEVICE_STORAGE_KEY, JSON.stringify(device));
  } catch {
    /* storage may be unavailable (private browsing, quota, disabled) -- best-effort */
  }
};

const clearStoredNativeDevice = (): void => {
  try {
    localStorage.removeItem(PUSH_DEVICE_STORAGE_KEY);
  } catch {
    /* storage may be unavailable */
  }
};

// Preserve an explicit opt-out for this app session even if storage is blocked.
let runtimeNativePushOptedOut = false;

const isNativePushOptedOut = (): boolean => {
  if (runtimeNativePushOptedOut) return true;
  try {
    return localStorage.getItem(PUSH_NATIVE_OPT_OUT_KEY) === '1';
  } catch {
    return false;
  }
};

const setNativePushOptOut = (optedOut: boolean): void => {
  try {
    if (optedOut) {
      localStorage.setItem(PUSH_NATIVE_OPT_OUT_KEY, '1');
    } else {
      localStorage.removeItem(PUSH_NATIVE_OPT_OUT_KEY);
    }
    runtimeNativePushOptedOut = false;
  } catch {
    runtimeNativePushOptedOut = optedOut;
  }
};

let lastSavedToken: string | null = null;
let lastSavedUserId: string | null = null;
let inFlightRegistration: {
  token: string;
  userId: string | null;
  promise: Promise<boolean>;
} | null = null;
const pendingRegistrations = new Set<Promise<boolean>>();
let nativeOptOutInProgress = false;

const registerNativeDeviceToken = async (token: string): Promise<boolean> => {
  if (!token || !BACKEND_URL || nativeOptOutInProgress || isNativePushOptedOut()) return false;
  try {
    const info = await Device.getInfo();
    const platform = info.platform === 'ios' ? 'ios' : 'android';
    // Derive user identity from the current Supabase session only — never trust a client-supplied user_id.
    const { data: { session } } = await supabase.auth.getSession();
    if (nativeOptOutInProgress || isNativePushOptedOut()) return false;
    const userId = session?.user?.id ?? null;
    const stored = readStoredNativeDevice();
    if (stored?.token === token && lastSavedToken === token && lastSavedUserId === userId) {
      return true;
    }
    if (
      inFlightRegistration &&
      inFlightRegistration.token === token &&
      inFlightRegistration.userId === userId
    ) {
      return inFlightRegistration.promise;
    }

    const promise = (async (): Promise<boolean> => {
      const headers: Record<string, string> = { 'Content-Type': 'application/json' };
      if (session?.access_token) headers['Authorization'] = `Bearer ${session.access_token}`;
      const res = await fetch(`${BACKEND_URL}/api/push/register`, {
        method: 'POST',
        headers,
        body: JSON.stringify({ platform, token }),
      });
      if (!res.ok) {
        console.warn(TAG, 'register failed:', res.status, await res.text());
        return false;
      }
      lastSavedToken = token;
      lastSavedUserId = userId;
      writeStoredNativeDevice({ platform, token });
      return true;
    })().finally(() => {
      pendingRegistrations.delete(promise);
      if (inFlightRegistration?.promise === promise) {
        inFlightRegistration = null;
      }
    });

    inFlightRegistration = { token, userId, promise };
    pendingRegistrations.add(promise);
    return await promise;
  } catch (e) {
    console.warn(TAG, 'register error:', e);
    return false;
  }
};

export interface NativePushStatus {
  permission: PermissionState | 'unsupported';
  registered: boolean;
}

export const getNativePushStatus = async (): Promise<NativePushStatus> => {
  if (!Capacitor.isNativePlatform()) {
    return { permission: 'unsupported', registered: false };
  }
  try {
    const permStatus = await PushNotifications.checkPermissions();
    const stored = readStoredNativeDevice();
    return {
      permission: permStatus.receive,
      registered: permStatus.receive === 'granted' && Boolean(stored?.token) && !isNativePushOptedOut(),
    };
  } catch {
    return { permission: 'prompt', registered: false };
  }
};

export interface NativePushActionResult {
  ok: boolean;
  permission: PermissionState | 'unsupported';
  error?: string;
}

export const requestNativePushOptIn = async (): Promise<NativePushActionResult> => {
  if (!Capacitor.isNativePlatform()) {
    return { ok: false, permission: 'unsupported', error: 'not_native' };
  }
  let regHandle: { remove: () => Promise<void> | void } | null = null;
  let errHandle: { remove: () => Promise<void> | void } | null = null;
  let timer: number | undefined;
  let currentPermission: PermissionState = 'prompt';
  try {
    let permStatus = await PushNotifications.checkPermissions();
    currentPermission = permStatus.receive;
    if (permStatus.receive === 'prompt' || permStatus.receive === 'prompt-with-rationale') {
      permStatus = await PushNotifications.requestPermissions();
      currentPermission = permStatus.receive;
    }
    if (permStatus.receive !== 'granted') {
      return { ok: false, permission: permStatus.receive, error: 'permission_denied' };
    }

    setNativePushOptOut(false);

    let resolveToken!: (value: string) => void;
    let rejectToken!: (reason?: unknown) => void;
    const tokenPromise = new Promise<string>((resolve, reject) => {
      resolveToken = resolve;
      rejectToken = reject;
    });

    timer = window.setTimeout(() => {
      rejectToken(new Error('registration_timeout'));
    }, 8000);

    regHandle = await PushNotifications.addListener('registration', (token: Token) => {
      if (timer !== undefined) window.clearTimeout(timer);
      resolveToken(token.value);
    });
    errHandle = await PushNotifications.addListener('registrationError', (err) => {
      if (timer !== undefined) window.clearTimeout(timer);
      rejectToken(new Error(err?.error || 'registration_error'));
    });

    await PushNotifications.register();
    const tokenValue = await tokenPromise;
    const saved = await registerNativeDeviceToken(tokenValue);
    if (!saved) {
      return { ok: false, permission: 'granted', error: 'register_failed' };
    }
    window.dispatchEvent(new CustomEvent(NATIVE_PUSH_CHANGED_EVENT));
    return { ok: true, permission: 'granted' };
  } catch (e) {
    console.warn(TAG, 'requestNativePushOptIn error:', e);
    return {
      ok: false,
      permission: currentPermission,
      error: e instanceof Error ? e.message : 'opt_in_failed',
    };
  } finally {
    if (timer !== undefined) window.clearTimeout(timer);
    await Promise.allSettled([
      regHandle?.remove?.(),
      errHandle?.remove?.(),
    ]);
  }
};

export const unregisterNativePush = async (): Promise<{ ok: boolean; error?: string }> => {
  if (!Capacitor.isNativePlatform()) {
    return { ok: false, error: 'not_native' };
  }
  if (nativeOptOutInProgress) return { ok: false, error: 'unregister_in_progress' };
  nativeOptOutInProgress = true;
  try {
    await Promise.allSettled(pendingRegistrations);
    const stored = readStoredNativeDevice();
    const token = stored?.token ?? lastSavedToken;
    if (token) {
      if (!BACKEND_URL) {
        return { ok: false, error: 'backend_unavailable' };
      }
      const { data: { session } } = await supabase.auth.getSession();
      const headers: Record<string, string> = { 'Content-Type': 'application/json' };
      if (session?.access_token) headers['Authorization'] = `Bearer ${session.access_token}`;
      const res = await fetch(`${BACKEND_URL}/api/push/unregister`, {
        method: 'DELETE',
        headers,
        body: JSON.stringify({ token }),
      });
      if (!res.ok) {
        console.warn(TAG, 'unregister failed:', res.status);
        return { ok: false, error: 'unregister_failed' };
      }
    }
    if (typeof PushNotifications.unregister === 'function') {
      try {
        await PushNotifications.unregister();
      } catch (e) {
        console.warn(TAG, 'native unregister error:', e);
      }
    }
    setNativePushOptOut(true);
    clearStoredNativeDevice();
    lastSavedToken = null;
    lastSavedUserId = null;
    window.dispatchEvent(new CustomEvent(NATIVE_PUSH_CHANGED_EVENT));
    return { ok: true };
  } catch (e) {
    console.warn(TAG, 'unregister error:', e);
    return { ok: false, error: e instanceof Error ? e.message : 'unregister_failed' };
  } finally {
    nativeOptOutInProgress = false;
  }
};

export const PushNotificationsManager = () => {
  const navigate = useNavigate();
  const listenersRef = useRef<{ remove: () => Promise<void> | void }[]>([]);

  const clearListeners = useCallback(() => {
    for (const handle of listenersRef.current) {
      void handle.remove();
    }
    listenersRef.current = [];
  }, []);

  useEffect(() => {
    if (!Capacitor.isNativePlatform()) return;

    let disposed = false;

    const attachListener = (
      handlePromise: Promise<{ remove: () => Promise<void> | void }>,
    ) => {
      handlePromise
        .then((handle) => {
          if (disposed) {
            void handle.remove();
          } else {
            listenersRef.current.push(handle);
          }
        })
        .catch((e) => console.warn(TAG, 'listener attach error:', e));
    };

    const setup = async () => {
      try {
        // Loading Chat/Profile must never prompt for notification permission.
        clearListeners();
        const permStatus = await PushNotifications.checkPermissions();
        if (disposed || permStatus.receive !== 'granted' || isNativePushOptedOut()) {
          if (permStatus.receive !== 'granted') {
            console.info(TAG, 'push permission not granted on mount; skipping automatic prompt');
          }
          return;
        }
        attachListener(
          PushNotifications.addListener('registration', (token: Token) => {
            void registerNativeDeviceToken(token.value);
          }),
        );
        attachListener(
          PushNotifications.addListener('pushNotificationReceived', (n: PushNotificationSchema) => {
            toast(n.title || 'AskMukthiGuru', { description: n.body });
          }),
        );
        attachListener(
          PushNotifications.addListener('pushNotificationActionPerformed', (a: ActionPerformed) => {
            const data = a.notification?.data || {};
            navigate(sanitizeDeepLink(data.deep_link));
          }),
        );
        await PushNotifications.register();
      } catch (e) {
        console.warn(TAG, 'setup error:', e);
      }
    };

    void setup();
    const onNativePushChanged = () => {
      void setup();
    };
    window.addEventListener(NATIVE_PUSH_CHANGED_EVENT, onNativePushChanged);

    return () => {
      disposed = true;
      window.removeEventListener(NATIVE_PUSH_CHANGED_EVENT, onNativePushChanged);
      clearListeners();
    };
  }, [clearListeners, navigate]);

  return null;
};
