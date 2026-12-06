/**
 * useWebPush — register a push-only service worker, subscribe via VAPID,
 * and persist the subscription to Supabase. Safe to call in browsers that
 * don't support Push (will simply return supported=false).
 */
import { useCallback, useEffect, useRef, useState } from 'react';
import { supabase } from '@/integrations/supabase/client';

const SW_PATH = '/push-sw.js';
// A service worker's default scope is its own directory ("/", since the
// script lives at the root) — the same scope src/main.tsx registers /sw.js
// under. Two registrations at the same scope collide: registering one can
// replace the other's registration outright. Restrict this one to a narrow
// scope it doesn't need real pages under; push delivery targets the
// registration directly and is unaffected by scope. (OH-P1-03, 2026-08-24)
const SW_SCOPE = '/push/';
const getVapidPublicKey = (): string =>
  ((import.meta.env.VITE_VAPID_PUBLIC_KEY as string | undefined) ?? '').trim();

const hasWebPushApis = (): boolean =>
  typeof window !== 'undefined' &&
  'serviceWorker' in navigator &&
  'PushManager' in window &&
  'Notification' in window &&
  typeof Notification !== 'undefined';

const urlBase64ToUint8Array = (base64String: string): Uint8Array => {
  const padding = '='.repeat((4 - (base64String.length % 4)) % 4);
  const base64 = (base64String + padding).replace(/-/g, '+').replace(/_/g, '/');
  const raw = atob(base64);
  const out = new Uint8Array(raw.length);
  for (let i = 0; i < raw.length; i += 1) out[i] = raw.charCodeAt(i);
  return out;
};

const arrayBufferToBase64 = (buffer: ArrayBuffer | null): string => {
  if (!buffer) return '';
  const bytes = new Uint8Array(buffer);
  let binary = '';
  for (let i = 0; i < bytes.length; i += 1) binary += String.fromCharCode(bytes[i]);
  return btoa(binary);
};

export interface WebPushState {
  supported: boolean;
  vapidConfigured: boolean;
  permission: NotificationPermission | 'unsupported';
  subscribed: boolean;
  loading: boolean;
  error: string | null;
}

export const useWebPush = () => {
  const lastErrorRef = useRef<string | null>(null);
  const [state, setState] = useState<WebPushState>(() => ({
    supported: false,
    vapidConfigured: Boolean(getVapidPublicKey()),
    permission: 'default',
    subscribed: false,
    loading: false,
    error: null,
  }));

  const setErrorCode = useCallback((error: string | null) => {
    lastErrorRef.current = error;
  }, []);

  useEffect(() => {
    const vapidConfigured = Boolean(getVapidPublicKey());
    const supported = hasWebPushApis();
    if (!supported) {
      setState((s) => ({
        ...s,
        supported: false,
        vapidConfigured,
        permission: 'unsupported',
        subscribed: false,
      }));
      return;
    }

    let cancelled = false;
    (async () => {
      try {
        const currentPermission = Notification.permission;
        const reg = await navigator.serviceWorker.getRegistration(SW_SCOPE);
        const existing = reg ? await reg.pushManager.getSubscription() : null;
        const canDeliver = currentPermission === 'granted' && vapidConfigured;
        if (!cancelled) {
          setState((s) => ({
            ...s,
            supported: true,
            vapidConfigured,
            permission: currentPermission,
            subscribed: Boolean(existing) && canDeliver,
          }));
        }
      } catch (error) {
        // Some browsers/CDN service-worker shims reject capability probes with
        // AbortError. Treat that as unavailable rather than leaking an
        // unhandled rejection or showing a prompt that cannot succeed.
        const isAbort = error instanceof DOMException && error.name === 'AbortError';
        if (!isAbort) {
          console.debug('[WebPush] capability probe unavailable', error);
        }
        if (!cancelled) {
          setState((s) => ({
            ...s,
            supported: false,
            vapidConfigured,
            permission: 'unsupported',
            subscribed: false,
            error: isAbort ? 'service_worker_probe_aborted' : 'service_worker_probe_failed',
          }));
        }
      }
    })();

    return () => {
      cancelled = true;
    };
  }, []);

  const subscribe = useCallback(async (): Promise<boolean> => {
    const vapidKey = getVapidPublicKey();
    if (!vapidKey) {
      setErrorCode('vapid_key_missing');
      setState((s) => ({
        ...s,
        vapidConfigured: false,
        subscribed: false,
        error: 'vapid_key_missing',
      }));
      return false;
    }
    if (!hasWebPushApis()) {
      setErrorCode('push_unsupported');
      setState((s) => ({
        ...s,
        supported: false,
        vapidConfigured: true,
        permission: 'unsupported',
        subscribed: false,
        error: 'push_unsupported',
      }));
      return false;
    }

    setErrorCode(null);
    setState((s) => ({ ...s, loading: true, vapidConfigured: true, error: null }));
    let createdSubscription: PushSubscription | null = null;
    try {
      if (Notification.permission === 'denied') {
        setErrorCode('permission_denied');
        setState((s) => ({
          ...s,
          loading: false,
          permission: 'denied',
          subscribed: false,
          error: 'permission_denied',
        }));
        return false;
      }

      // Check auth session BEFORE reg.pushManager.subscribe() to avoid creating an orphan browser subscription when logged out.
      const { data: { session }, error: sessionError } = await supabase.auth.getSession();
      if (sessionError || !session?.user?.id) {
        setErrorCode('not_authenticated');
        setState((s) => ({
          ...s,
          loading: false,
          permission: Notification.permission,
          subscribed: false,
          error: 'not_authenticated',
        }));
        return false;
      }

      const permission =
        Notification.permission === 'granted'
          ? 'granted'
          : await Notification.requestPermission();
      if (permission !== 'granted') {
        setErrorCode(permission === 'denied' ? 'permission_denied' : null);
        setState((s) => ({
          ...s,
          loading: false,
          permission,
          subscribed: false,
          error: permission === 'denied' ? 'permission_denied' : null,
        }));
        return false;
      }

      const reg =
        (await navigator.serviceWorker.getRegistration(SW_SCOPE)) ??
        (await navigator.serviceWorker.register(SW_PATH, { scope: SW_SCOPE }));
      const sub = await reg.pushManager.subscribe({
        userVisibleOnly: true,
        applicationServerKey: urlBase64ToUint8Array(vapidKey).buffer as ArrayBuffer,
      });
      createdSubscription = sub;
      const json = sub.toJSON();
      const { error: upsertError } = await supabase.from('push_subscriptions').upsert(
        {
          user_id: session.user.id,
          endpoint: sub.endpoint,
          p256dh: (json.keys && json.keys.p256dh) || arrayBufferToBase64(sub.getKey('p256dh')),
          auth: (json.keys && json.keys.auth) || arrayBufferToBase64(sub.getKey('auth')),
        },
        { onConflict: 'user_id,endpoint' },
      );

      if (upsertError) {
        try {
          await sub.unsubscribe();
        } catch {
          /* best-effort rollback */
        }
        setErrorCode('subscription_save_failed');
        setState({
          supported: true,
          vapidConfigured: true,
          permission: 'granted',
          subscribed: false,
          loading: false,
          error: 'subscription_save_failed',
        });
        return false;
      }

      setErrorCode(null);
      setState({
        supported: true,
        vapidConfigured: true,
        permission: 'granted',
        subscribed: true,
        loading: false,
        error: null,
      });
      return true;
    } catch (e) {
      if (createdSubscription) {
        try {
          await createdSubscription.unsubscribe();
        } catch {
          /* best-effort rollback when persistence or subscription setup fails */
        }
      }
      const msg = e instanceof Error ? e.message : 'subscribe_failed';
      setErrorCode(msg);
      setState((s) => ({
        ...s,
        loading: false,
        subscribed: false,
        permission: hasWebPushApis() ? Notification.permission : 'unsupported',
        error: msg,
      }));
      return false;
    }
  }, [setErrorCode]);

  const unsubscribe = useCallback(async (): Promise<boolean> => {
    if (!hasWebPushApis()) {
      setErrorCode(null);
      setState((s) => ({ ...s, subscribed: false, loading: false }));
      return true;
    }
    setErrorCode(null);
    setState((s) => ({ ...s, loading: true, error: null }));
    try {
      const reg = await navigator.serviceWorker.getRegistration(SW_SCOPE);
      const sub = reg ? await reg.pushManager.getSubscription() : null;
      if (!sub) {
        setState((s) => ({ ...s, subscribed: false, loading: false, error: null }));
        return true;
      }

      const endpoint = sub.endpoint;
      const { data: { session } } = await supabase.auth.getSession();
      // Only query Supabase DELETE when an authenticated session owns the row;
      // anonymous callers lack DELETE grant / auth.uid(), yet must still remove the local browser PushSubscription.
      if (session?.user?.id) {
        const { error: deleteError } = await supabase
          .from('push_subscriptions')
          .delete()
          .eq('endpoint', endpoint)
          .eq('user_id', session.user.id);
        if (deleteError) {
          setErrorCode('subscription_delete_failed');
          setState((s) => ({
            ...s,
            loading: false,
            error: 'subscription_delete_failed',
          }));
          return false;
        }
      }

      await sub.unsubscribe();
      setState((s) => ({
        ...s,
        subscribed: false,
        loading: false,
        error: null,
      }));
      return true;
    } catch (e) {
      const msg = e instanceof Error ? e.message : 'unsubscribe_failed';
      setErrorCode(msg);
      setState((s) => ({
        ...s,
        loading: false,
        error: msg,
      }));
      return false;
    }
  }, [setErrorCode]);

  const getLastError = useCallback(() => lastErrorRef.current, []);

  return { ...state, subscribe, unsubscribe, getLastError };
};
