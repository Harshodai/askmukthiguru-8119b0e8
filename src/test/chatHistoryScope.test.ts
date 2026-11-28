import type { AuthChangeEvent, Session } from '@supabase/supabase-js';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import {
  captureChatHistoryScope, scopedChatAccessToken, scopedChatKey, subscribeChatHistoryScope,
} from '@/lib/chatHistoryScope';
import {
  createNewConversation, getCurrentConversationId, loadAllFeedback, loadConversations,
  saveConversation, saveFeedback, setCurrentConversationId, syncConversationsFromCloud,
} from '@/lib/chatStorage';
import { sendMessage, uploadChatAttachment } from '@/lib/chat/transport';
import { setAIProvider } from '@/lib/chat/config';

const auth = vi.hoisted(() => ({
  listener: undefined as ((event: AuthChangeEvent, session: Session | null) => void) | undefined,
  from: vi.fn(),
}));

vi.mock('@/integrations/supabase/client', () => ({
  supabase: {
    auth: {
      getSession: vi.fn(async () => ({ data: { session: null }, error: null })),
      onAuthStateChange: vi.fn((listener: typeof auth.listener) => { auth.listener = listener; }),
    },
    from: auth.from,
  },
}));

function authEvent(event: AuthChangeEvent, tenant?: string, userId = 'seeker', stamp = 1) {
  // The browser uses the payload only for cache partitioning. Supabase
  // authenticates the original bearer for all database calls.
  const claims = { sub: userId, tenant_id: tenant, iat: stamp, app_metadata: { tenant_id: 'unused' } };
  const token = `header.${btoa(JSON.stringify(claims)).replace(/=+$/, '')}.signature`;
  auth.listener!(
    event,
    event === 'SIGNED_OUT' ? null : { access_token: token, user: { id: userId } } as Session,
  );
  return token;
}

function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((done) => { resolve = done; });
  return { promise, resolve };
}

function query(result: Promise<unknown> = Promise.resolve({ data: [], error: null })) {
  const builder = {
    select: vi.fn(() => builder),
    eq: vi.fn(() => builder),
    order: vi.fn(() => builder),
    limit: vi.fn(() => builder),
    setHeader: vi.fn(() => result),
  };
  return builder;
}

describe('chat history identity scope', () => {
  beforeEach(async () => {
    localStorage.clear();
    auth.from.mockReset().mockImplementation(() => query());
    await captureChatHistoryScope();
    authEvent('SIGNED_OUT');
  });
  afterEach(() => vi.unstubAllGlobals());

  it('retains old unowned data and partitions conversation, pointer and feedback by both claims', async () => {
    const previous = createNewConversation();
    localStorage.setItem('askmukthiguru_conversations', JSON.stringify([previous]));
    expect(await loadConversations()).toEqual([]);
    expect(localStorage.getItem('askmukthiguru_conversations')).toBe(JSON.stringify([previous]));

    authEvent('SIGNED_IN', 'alpha');
    const saved = createNewConversation();
    await saveConversation(saved, false);
    await setCurrentConversationId(saved.id);
    saveFeedback('previous-answer', { vote: 'up', tags: [], timestamp: new Date() });
    expect((await loadConversations()).map((conversation) => conversation.id)).toEqual([saved.id]);

    authEvent('TOKEN_REFRESHED', 'beta');
    expect(await loadConversations()).toEqual([]);
    expect(await getCurrentConversationId()).toBeNull();
    expect(loadAllFeedback()).toEqual({});

    authEvent('SIGNED_IN', 'alpha', 'different-user');
    expect(await loadConversations()).toEqual([]);
    authEvent('SIGNED_IN', 'alpha');
    expect(await getCurrentConversationId()).toBe(saved.id);
    expect(loadAllFeedback()['previous-answer'].vote).toBe('up');
  });

  it('preserves a scope on same-tenant token renewal and invalidates prior captures after a switch', async () => {
    const observed = vi.fn();
    const unsubscribe = subscribeChatHistoryScope(observed);
    const originalToken = authEvent('SIGNED_IN');
    const first = (await captureChatHistoryScope())!;
    expect(first.tenantId).toBe('oneness');
    expect(scopedChatAccessToken(first)).toBe(originalToken);

    const renewedToken = authEvent('TOKEN_REFRESHED', 'oneness', 'seeker', 2);
    expect(scopedChatAccessToken(first)).toBe(renewedToken);
    expect(observed).toHaveBeenCalledTimes(1);

    authEvent('TOKEN_REFRESHED', 'beta');
    expect(() => scopedChatAccessToken(first)).toThrow('Chat session changed');
    expect(first.signal.aborted).toBe(true);
    await saveConversation(createNewConversation(), true, first);
    expect(await loadConversations()).toEqual([]);
    expect(observed).toHaveBeenCalledTimes(2);
    unsubscribe();
  });

  it('keeps old turn and attachment payloads off the network after rotation', async () => {
    setAIProvider({ provider: 'custom', endpoint: 'http://localhost:8000/api/chat' });
    const fetchMock = vi.fn();
    vi.stubGlobal('fetch', fetchMock);
    authEvent('SIGNED_IN', 'alpha');
    const outgoing = (await captureChatHistoryScope())!;
    authEvent('TOKEN_REFRESHED', 'beta');

    await expect(uploadChatAttachment(new File(['original scope'], 'private.txt'), 'en', outgoing))
      .rejects.toMatchObject({ name: 'AbortError' });
    await expect(sendMessage(
      [], 'original scope', 0, undefined, undefined, undefined, undefined,
      false, undefined, undefined, undefined, undefined, 'en', undefined, outgoing,
    )).rejects.toMatchObject({ name: 'AbortError' });
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it('discards a cloud result received after an authenticated tenant switch', async () => {
    const token = authEvent('SIGNED_IN', 'alpha');
    const fromScope = (await captureChatHistoryScope())!;
    const pending = deferred<unknown>();
    const builder = query(pending.promise);
    auth.from.mockReturnValue(builder);
    const read = syncConversationsFromCloud();
    await vi.waitFor(() => expect(builder.setHeader).toHaveBeenCalledWith('Authorization', `Bearer ${token}`));

    authEvent('TOKEN_REFRESHED', 'beta');
    const toScope = (await captureChatHistoryScope())!;
    pending.resolve({ data: [{ id: 'stale-cloud-item' }], error: null });
    expect(await read).toEqual([]);
    expect(auth.from).toHaveBeenCalledTimes(1);
    for (const scope of [fromScope, toScope]) {
      expect(localStorage.getItem(scopedChatKey(scope, 'askmukthiguru_conversations'))).toBeNull();
    }
  });
});
