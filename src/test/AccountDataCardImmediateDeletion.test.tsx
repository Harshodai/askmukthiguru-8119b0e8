import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const mocks = vi.hoisted(() => ({ invoke: vi.fn(), signOut: vi.fn(), clearChat: vi.fn() }));
vi.mock('@/integrations/supabase/client', () => ({
  supabase: {
    auth: {
      getSession: async () => ({ data: { session: { access_token: 'synthetic-token', user: { id: 'synthetic-user' } } } }),
      onAuthStateChange: () => ({ data: { subscription: { unsubscribe: vi.fn() } } }),
      signOut: mocks.signOut,
    },
    functions: { invoke: mocks.invoke },
  },
}));
vi.mock('@/lib/backendUrl', () => ({ BACKEND_URL: 'http://api.test' }));
vi.mock('@/lib/chatStorage', () => ({ clearLocalChatData: mocks.clearChat }));
vi.mock('@/hooks/use-toast', () => ({ useToast: () => ({ toast: vi.fn() }) }));

import { AccountDataCard } from '@/components/profile/settings/AccountDataCard';

const fetchMock = vi.fn();

async function reachConfirmation(retention = /Delete immediately/i) {
  render(<MemoryRouter><AccountDataCard /></MemoryRouter>);
  fireEvent.click(screen.getByText('Delete Account', { selector: 'summary' }));
  fireEvent.click(screen.getByRole('button', { name: 'Delete Account' }));
  fireEvent.click(screen.getByRole('button', { name: 'Continue to cancellation' }));
  fireEvent.click(await screen.findByRole('radio', { name: /Completed my journey/i }));
  fireEvent.click(screen.getByRole('button', { name: 'Continue' }));
  fireEvent.click(await screen.findByRole('button', { name: 'No thanks, continue cancellation' }));
  const dialog = await screen.findByRole('dialog');
  fireEvent.click(within(dialog).getByRole('radio', { name: retention }));
  fireEvent.click(within(dialog).getByRole('checkbox'));
  return within(dialog).getByRole('button', { name: 'Permanently Delete' });
}

beforeEach(() => {
  vi.stubGlobal('fetch', fetchMock);
  fetchMock.mockImplementation(async (url: string) => ({
    ok: true,
    json: async () => url.endsWith('exit-survey')
      ? { save_offer_type: 'test', save_offer: { headline: 'Offer', description: 'Offer details', cta: 'Stay', value: 'Offer' } }
      : url.endsWith('confirm-cancel')
        ? { status: 'cancelled_confirmed', deletion_date: '2030-01-01T00:00:00Z' }
        : { accepted: false },
  }));
  mocks.signOut.mockResolvedValue({ error: null });
  mocks.clearChat.mockResolvedValue(undefined);
});
afterEach(() => { cleanup(); vi.clearAllMocks(); vi.unstubAllGlobals(); });

describe('immediate account deletion', () => {
  it('calls the Edge function on confirmation without scheduling or waiting for Close', async () => {
    let resolveDelete!: (value: { error: null }) => void;
    mocks.invoke.mockReturnValue(new Promise((resolve) => { resolveDelete = resolve; }));
    const confirm = await reachConfirmation();
    fireEvent.click(confirm);
    expect(mocks.invoke).toHaveBeenCalledTimes(1);
    expect(mocks.invoke).toHaveBeenCalledWith('delete-my-account', { method: 'POST' });
    expect(confirm).toBeDisabled();
    expect(mocks.signOut).not.toHaveBeenCalled();
    expect(fetchMock.mock.calls.some(([url]) => String(url).endsWith('confirm-cancel'))).toBe(false);
    resolveDelete({ error: null });
    await waitFor(() => expect(mocks.signOut).toHaveBeenCalledTimes(1));
    expect(mocks.invoke).toHaveBeenCalledTimes(1);
  });

  it('keeps the account signed in and allows retry when Edge erasure fails', async () => {
    mocks.invoke.mockResolvedValueOnce({ error: new Error('Erasure unavailable') }).mockResolvedValueOnce({ error: null });
    const confirm = await reachConfirmation();
    fireEvent.click(confirm);
    expect(await screen.findByRole('alert')).toHaveTextContent('Erasure unavailable');
    expect(mocks.signOut).not.toHaveBeenCalled();
    expect(mocks.clearChat).not.toHaveBeenCalled();
    expect(confirm).toBeEnabled();
    fireEvent.click(confirm);
    await waitFor(() => expect(mocks.signOut).toHaveBeenCalledTimes(1));
    expect(mocks.invoke).toHaveBeenCalledTimes(2);
    expect(fetchMock.mock.calls.some(([url]) => String(url).endsWith('confirm-cancel'))).toBe(false);
  });

  it.each([
    [/Keep 30 days/i, 'keep_30_days'],
    [/Keep 90 days/i, 'keep_90_days'],
  ])('preserves scheduled cancellation for %s', async (label, retention) => {
    const confirm = await reachConfirmation(label);
    fireEvent.click(confirm);
    await screen.findByRole('heading', { name: 'Your account is scheduled for deletion' });
    const call = fetchMock.mock.calls.find(([url]) => String(url).endsWith('confirm-cancel'));
    expect(JSON.parse(call![1].body)).toEqual({ confirm: true, data_retention: retention });
    expect(mocks.invoke).not.toHaveBeenCalled();
  });
});
