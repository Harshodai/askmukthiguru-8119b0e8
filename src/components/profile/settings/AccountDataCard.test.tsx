import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { MemoryRouter } from 'react-router-dom';

const mocks = vi.hoisted(() => ({
  getSession: vi.fn(),
  onAuthStateChange: vi.fn(),
  invoke: vi.fn(),
  toast: vi.fn(),
  downloadBlob: vi.fn(),
  authListener: undefined as ((event: string, session: unknown) => void) | undefined,
  unsubscribe: vi.fn(),
}));

vi.mock('@/integrations/supabase/client', () => ({
  supabase: {
    auth: {
      getSession: mocks.getSession,
      onAuthStateChange: mocks.onAuthStateChange,
    },
    functions: { invoke: mocks.invoke },
  },
}));
vi.mock('@/hooks/use-toast', () => ({ useToast: () => ({ toast: mocks.toast }) }));
vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (_key: string, fallback?: string) => fallback ?? '' }),
}));
vi.mock('@/lib/downloadBlob', () => ({ downloadBlob: mocks.downloadBlob }));
vi.mock('@/lib/memoryApi', () => ({ memoryApi: { deleteAll: vi.fn() } }));
vi.mock('@/lib/chatStorage', () => ({ clearLocalChatData: vi.fn() }));
vi.mock('@/lib/chat/responsePreferences', () => ({ clearResponsePreferences: vi.fn() }));
vi.mock('@/lib/profileStorage', () => ({
  deleteAllData: vi.fn(),
  exportAllData: vi.fn(() => ({})),
  resetProfile: vi.fn(),
}));

import { AccountDataCard } from './AccountDataCard';

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (reason?: unknown) => void;
  const promise = new Promise<T>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

const sessionA = {
  access_token: 'signed-session-for-a',
  user: { id: 'synthetic-user-a' },
};
const sessionB = {
  access_token: 'signed-session-for-b',
  user: { id: 'synthetic-user-b' },
};

function renderCard() {
  return render(
    <MemoryRouter>
      <AccountDataCard />
    </MemoryRouter>,
  );
}

function startExport() {
  fireEvent.click(screen.getByRole('button', { name: /export cloud data/i }));
}

describe('AccountDataCard cloud export session binding', () => {
  beforeEach(() => {
    mocks.getSession.mockReset();
    mocks.onAuthStateChange.mockReset();
    mocks.invoke.mockReset();
    mocks.toast.mockReset();
    mocks.downloadBlob.mockReset();
    mocks.unsubscribe.mockReset();
    mocks.authListener = undefined;
    mocks.onAuthStateChange.mockImplementation((callback) => {
      mocks.authListener = callback;
      return { data: { subscription: { unsubscribe: mocks.unsubscribe } } };
    });
  });

  afterEach(() => cleanup());

  it('uses the initiating signed session and delivers only while that session stays active', async () => {
    const response = deferred<{ data: unknown; error: null }>();
    mocks.getSession
      .mockResolvedValueOnce({ data: { session: sessionA } })
      .mockResolvedValueOnce({ data: { session: sessionA } });
    mocks.invoke.mockReturnValue(response.promise);
    renderCard();
    mocks.authListener?.('INITIAL_SESSION', sessionA);

    startExport();
    await waitFor(() => expect(mocks.invoke).toHaveBeenCalledOnce());
    expect(mocks.invoke).toHaveBeenCalledWith('export-my-data', {
      headers: { Authorization: `Bearer ${sessionA.access_token}` },
    });

    await act(async () => {
      response.resolve({ data: { user: { id: sessionA.user.id }, private: 'A-only' }, error: null });
      await response.promise;
    });
    await waitFor(() => expect(mocks.downloadBlob).toHaveBeenCalledOnce());
    const downloaded = mocks.downloadBlob.mock.calls[0][0] as Blob;
    expect(downloaded.type).toBe('application/json');
    const contents = await new Promise<string>((resolve, reject) => {
      const reader = new FileReader();
      reader.onload = () => resolve(String(reader.result));
      reader.onerror = () => reject(reader.error);
      reader.readAsText(downloaded);
    });
    expect(contents).toContain('A-only');
  });

  it('discards a deferred A response when the active signed-in user becomes B', async () => {
    const response = deferred<{ data: unknown; error: null }>();
    mocks.getSession
      .mockResolvedValueOnce({ data: { session: sessionA } })
      .mockResolvedValueOnce({ data: { session: sessionB } });
    mocks.invoke.mockReturnValue(response.promise);
    renderCard();

    startExport();
    await waitFor(() => expect(mocks.invoke).toHaveBeenCalledOnce());
    expect(mocks.invoke.mock.calls[0][1].headers.Authorization).toBe(
      `Bearer ${sessionA.access_token}`,
    );

    await act(async () => {
      response.resolve({ data: { user: { id: sessionA.user.id }, private: 'A-only' }, error: null });
      await response.promise;
    });
    await waitFor(() => expect(mocks.getSession).toHaveBeenCalledTimes(2));
    expect(mocks.downloadBlob).not.toHaveBeenCalled();
  });

  it('refuses a response whose exported identity differs from the initiating session', async () => {
    const response = deferred<{ data: unknown; error: null }>();
    mocks.getSession
      .mockResolvedValueOnce({ data: { session: sessionA } })
      .mockResolvedValueOnce({ data: { session: sessionA } });
    mocks.invoke.mockReturnValue(response.promise);
    renderCard();

    startExport();
    await waitFor(() => expect(mocks.invoke).toHaveBeenCalledOnce());
    await act(async () => {
      response.resolve({ data: { user: { id: sessionB.user.id }, private: 'B-only' }, error: null });
      await response.promise;
    });
    await waitFor(() => expect(mocks.toast).toHaveBeenCalledOnce());
    expect(mocks.downloadBlob).not.toHaveBeenCalled();
  });

  it('accepts same-user token rotation but still invokes with the click-time token', async () => {
    const refreshedSession = {
      access_token: 'rotated-session-for-a',
      user: { id: sessionA.user.id },
    };
    const response = deferred<{ data: unknown; error: null }>();
    mocks.getSession
      .mockResolvedValueOnce({ data: { session: sessionA } })
      .mockResolvedValueOnce({ data: { session: refreshedSession } });
    mocks.invoke.mockReturnValue(response.promise);
    renderCard();

    startExport();
    await waitFor(() => expect(mocks.invoke).toHaveBeenCalledOnce());
    expect(mocks.invoke).toHaveBeenCalledWith('export-my-data', {
      headers: { Authorization: `Bearer ${sessionA.access_token}` },
    });
    await act(async () => {
      mocks.authListener?.('TOKEN_REFRESHED', refreshedSession);
      response.resolve({ data: { user: { id: sessionA.user.id }, private: 'A-only' }, error: null });
      await response.promise;
    });
    await waitFor(() => expect(mocks.downloadBlob).toHaveBeenCalledOnce());
  });

  it('discards a deferred response after sign-out or component unmount', async () => {
    const response = deferred<{ data: unknown; error: null }>();
    mocks.getSession.mockResolvedValueOnce({ data: { session: sessionA } });
    mocks.invoke.mockReturnValue(response.promise);
    const view = renderCard();

    startExport();
    await waitFor(() => expect(mocks.invoke).toHaveBeenCalledOnce());
    await act(async () => {
      mocks.authListener?.('SIGNED_OUT', null);
      response.resolve({ data: { user: { id: sessionA.user.id }, private: 'A-only' }, error: null });
      await response.promise;
    });
    expect(mocks.downloadBlob).not.toHaveBeenCalled();

    const secondResponse = deferred<{ data: unknown; error: null }>();
    mocks.getSession.mockResolvedValueOnce({ data: { session: sessionA } });
    mocks.invoke.mockReturnValue(secondResponse.promise);
    startExport();
    await waitFor(() => expect(mocks.invoke).toHaveBeenCalledTimes(2));
    view.unmount();
    await act(async () => {
      secondResponse.resolve({ data: { user: { id: sessionA.user.id }, private: 'A-only' }, error: null });
      await secondResponse.promise;
    });
    expect(mocks.downloadBlob).not.toHaveBeenCalled();
    expect(mocks.unsubscribe).toHaveBeenCalledOnce();
  });
});
