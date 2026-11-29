import { useSyncExternalStore } from 'react';
import type { Session } from '@supabase/supabase-js';
import { supabase } from '@/integrations/supabase/client';

const DEFAULT_TENANT = 'oneness';
export const CHAT_HISTORY_PREFIX = 'askmukthiguru_chat_scope_v1:';

export type ChatHistoryScope = Readonly<{
  key: string;
  userId: string | null;
  tenantId: string | null;
  token: string | null;
  generation: number;
  signal: AbortSignal;
}>;

let scope: ChatHistoryScope | null = null;
let generation = 0;
let scopeController: AbortController | null = null;
let started = false;
let initialRead: Promise<void> | null = null;
let authEvents = 0;
const listeners = new Set<() => void>();

function tenantClaim(token: string): string | null {
  try {
    const payload = token.split('.')[1];
    if (!payload) return null;
    const decoded = atob(payload.replace(/-/g, '+').replace(/_/g, '/'));
    const claims = JSON.parse(new TextDecoder().decode(Uint8Array.from(decoded, (ch) => ch.charCodeAt(0))));
    if (claims.tenant_id == null || claims.tenant_id === '') return DEFAULT_TENANT;
    if (typeof claims.tenant_id !== 'string') return null;
    return claims.tenant_id.trim() || DEFAULT_TENANT;
  } catch {
    return null;
  }
}

function applySession(session: Session | null) {
  const userId = session?.user?.id ?? null;
  const token = session?.access_token ?? null;
  // This claim chooses a browser cache namespace. Supabase authenticates the
  // original token and stamps the database row from its own verified claim.
  const tenant = token ? tenantClaim(token) : null;
  const key = userId ? (tenant ? JSON.stringify([userId, tenant]) : null) : 'guest';
  if (key === scope?.key) {
    if (scope && scope.token !== token) scope = { ...scope, token };
    return;
  }
  if (key === null && scope === null) return;
  generation += 1;
  const previousController = scopeController;
  scopeController = key === null ? null : new AbortController();
  scope = scopeController && key !== null
    ? { key, userId, tenantId: tenant, token, generation, signal: scopeController.signal }
    : null;
  previousController?.abort();
  listeners.forEach((listener) => listener());
}

function start() {
  if (started) return;
  started = true;
  supabase.auth.onAuthStateChange?.((_event, session) => {
    authEvents += 1;
    applySession(session);
  });
  const observed = authEvents;
  initialRead = (async () => {
    try {
      const response = await supabase.auth.getSession();
      if (response && !response.error && observed === authEvents) applySession(response.data.session);
    } catch {
      // Until the auth state is known, neither guest nor account data is read.
    }
  })();
}

export function subscribeChatHistoryScope(listener: () => void): () => void {
  listeners.add(listener);
  start();
  return () => { listeners.delete(listener); };
}

export function getChatHistoryGeneration(): number {
  return generation;
}

export function useChatHistoryGeneration(): number {
  return useSyncExternalStore(subscribeChatHistoryScope, getChatHistoryGeneration);
}

export function getCachedChatHistoryScope(): ChatHistoryScope | null {
  start();
  return scope;
}

export async function captureChatHistoryScope(expected?: ChatHistoryScope | null): Promise<ChatHistoryScope | null> {
  start();
  if (expected !== undefined) return expected && isCurrentChatHistoryScope(expected) ? scope : null;
  if (!scope) await initialRead;
  return scope;
}

export function isCurrentChatHistoryScope(value: ChatHistoryScope): boolean {
  return value.generation === scope?.generation;
}

export function assertCurrentChatHistoryScope(value?: ChatHistoryScope): void {
  if (value && !isCurrentChatHistoryScope(value)) {
    throw new DOMException('Chat session changed', 'AbortError');
  }
}

export function scopedChatAccessToken(value: ChatHistoryScope): string | undefined {
  assertCurrentChatHistoryScope(value);
  return scope?.token ?? undefined;
}

export function scopedChatKey(value: ChatHistoryScope, key: string): string {
  return `${CHAT_HISTORY_PREFIX}${encodeURIComponent(value.key)}:${key}`;
}
