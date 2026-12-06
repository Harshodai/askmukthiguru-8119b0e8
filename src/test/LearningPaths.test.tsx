import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import LearningPaths from '@/pages/LearningPaths';
import i18n from '@/i18n';

const session = vi.hoisted(() => vi.fn());
const auth = vi.hoisted(() => ({ change: (_event: string) => {} }));
vi.mock('@/integrations/supabase/client', () => ({ supabase: { auth: { getSession: session, onAuthStateChange: (callback: (event: string) => void) => { auth.change = callback; return { data: { subscription: { unsubscribe: vi.fn() } } }; } } } }));
vi.mock('@/components/layout/PublicShell', () => ({ PublicShell: ({ children }: { children: React.ReactNode }) => <>{children}</> }));
const sample = { path_id: 'one', title: 'Attention', steps: [
  { evidence_id: 'a', source_title: 'Foundation', source_url: 'https://example.com/a', prerequisites: [] },
  { evidence_id: 'b', source_title: 'Practice', source_url: 'https://example.com/b', prerequisites: [{ evidence_id: 'a', explanation: 'Builds on attention.' }] },
] };
const renderPage = () => render(<MemoryRouter><LearningPaths /></MemoryRouter>);

describe('reviewed learning paths', () => {
  beforeEach(() => { session.mockReset(); session.mockResolvedValue({ data: { session: { access_token: 'token' } } }); });
  afterEach(async () => { await i18n.changeLanguage('en'); });
  it('loads the list then rechecks and shows ordered sources and prerequisites', async () => {
    const fetcher = vi.fn().mockResolvedValueOnce({ ok: true, json: async () => ({ paths: [sample], next_offset: null }) })
      .mockResolvedValueOnce({ ok: true, json: async () => sample })
      .mockResolvedValueOnce({ ok: true, json: async () => ({ revision_id: 'one', completed_evidence_ids: ['a'] }) })
      .mockResolvedValueOnce({ ok: true, json: async () => ({ recorded: true, event_type: 'completed', evidence_id: 'b' }) });
    vi.stubGlobal('fetch', fetcher);
    renderPage();
    fireEvent.click(await screen.findByRole('button', { name: /attention/i }));
    expect(await screen.findByText('Builds on attention.')).toBeInTheDocument();
    const links = screen.getAllByRole('link', { name: /open source teaching/i });
    expect(links.map((link) => link.getAttribute('href'))).toEqual(['https://example.com/a', 'https://example.com/b']);
    expect(fetcher.mock.calls[1][1]).toMatchObject({ cache: 'no-store', headers: { Authorization: 'Bearer token' } });
    expect(screen.getByRole('button', { name: /completed/i })).toHaveAttribute('aria-pressed', 'true');
    expect(screen.getByText('1 of 2 teachings complete')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: /mark teaching complete/i }));
    await waitFor(() => expect(fetcher).toHaveBeenCalledTimes(4));
    expect(fetcher.mock.calls[3][1]).toMatchObject({ method: 'POST', cache: 'no-store', body: JSON.stringify({ evidence_id: 'b', completed: true }) });
  });
  it('does not show stale sources when detail is withdrawn', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValueOnce({ ok: true, json: async () => ({ paths: [sample], next_offset: null }) }).mockResolvedValueOnce({ ok: false, status: 404 }));
    renderPage();
    fireEvent.click(await screen.findByRole('button', { name: /attention/i }));
    expect(await screen.findByText(/no longer available/i)).toBeInTheDocument();
    expect(screen.queryByRole('link', { name: /open source teaching/i })).not.toBeInTheDocument();
  });
  it('hides stale sources when the path is withdrawn between detail and progress reads', async () => {
    vi.stubGlobal('fetch', vi.fn()
      .mockResolvedValueOnce({ ok: true, json: async () => ({ paths: [sample], next_offset: null }) })
      .mockResolvedValueOnce({ ok: true, json: async () => sample })
      .mockResolvedValueOnce({ ok: false, status: 404 }));
    renderPage();
    fireEvent.click(await screen.findByRole('button', { name: /attention/i }));
    expect(await screen.findByText(/no longer available/i)).toBeInTheDocument();
    expect(screen.queryByRole('link', { name: /open source teaching/i })).not.toBeInTheDocument();
    expect(screen.queryByText(/of 2 teachings complete/i)).not.toBeInTheDocument();
  });
  it('does not track progress without consent and links to consent settings', async () => {
    vi.stubGlobal('fetch', vi.fn()
      .mockResolvedValueOnce({ ok: true, json: async () => ({ paths: [sample], next_offset: null }) })
      .mockResolvedValueOnce({ ok: true, json: async () => sample })
      .mockResolvedValueOnce({ ok: false, status: 403 }));
    renderPage();
    fireEvent.click(await screen.findByRole('button', { name: /attention/i }));
    expect(await screen.findByText(/turn on memory consent/i)).toBeInTheDocument();
    expect(screen.getByRole('link', { name: /manage memory consent/i })).toHaveAttribute('href', '/profile?tab=memory');
    expect(screen.getAllByRole('button', { name: /mark teaching complete/i })[0]).toBeDisabled();
    expect(screen.queryByText(/of 2 teachings complete/i)).not.toBeInTheDocument();
  });
  it('offers consent settings when the consent message is translated', async () => {
    await i18n.changeLanguage('hi');
    vi.stubGlobal('fetch', vi.fn()
      .mockResolvedValueOnce({ ok: true, json: async () => ({ paths: [sample], next_offset: null }) })
      .mockResolvedValueOnce({ ok: true, json: async () => sample })
      .mockResolvedValueOnce({ ok: false, status: 403 }));
    renderPage();
    fireEvent.click(await screen.findByRole('button', { name: /attention/i }));
    expect(await screen.findByText(i18n.t('learningPaths.progressConsent'))).toBeInTheDocument();
    expect(screen.getByRole('link', { name: i18n.t('learningPaths.manageConsent') })).toHaveAttribute('href', '/profile?tab=memory');
    expect(screen.queryByText(i18n.t('learningPaths.progressSummary', { completed: 0, total: 2 }))).not.toBeInTheDocument();
  });
  it('shows unavailable progress without a count or consent link', async () => {
    vi.stubGlobal('fetch', vi.fn()
      .mockResolvedValueOnce({ ok: true, json: async () => ({ paths: [sample], next_offset: null }) })
      .mockResolvedValueOnce({ ok: true, json: async () => sample })
      .mockResolvedValueOnce({ ok: false, status: 503 }));
    renderPage();
    fireEvent.click(await screen.findByRole('button', { name: /attention/i }));
    expect(await screen.findByText(/progress is temporarily unavailable/i)).toBeInTheDocument();
    expect(screen.queryByText(/of 2 teachings complete/i)).not.toBeInTheDocument();
    expect(screen.queryByRole('link', { name: /manage memory consent/i })).not.toBeInTheDocument();
    expect(screen.getAllByRole('button', { name: /mark teaching complete/i })[0]).toBeDisabled();
  });
  it('stops showing progress when consent is withdrawn during an update', async () => {
    vi.stubGlobal('fetch', vi.fn()
      .mockResolvedValueOnce({ ok: true, json: async () => ({ paths: [sample], next_offset: null }) })
      .mockResolvedValueOnce({ ok: true, json: async () => sample })
      .mockResolvedValueOnce({ ok: true, json: async () => ({ completed_evidence_ids: ['a'] }) })
      .mockResolvedValueOnce({ ok: false, status: 403 }));
    renderPage();
    fireEvent.click(await screen.findByRole('button', { name: /attention/i }));
    fireEvent.click(await screen.findByRole('button', { name: /mark teaching complete/i }));
    expect(await screen.findByText(/turn on memory consent/i)).toBeInTheDocument();
    expect(screen.queryByText(/of 2 teachings complete/i)).not.toBeInTheDocument();
    expect(screen.getByRole('link', { name: /manage memory consent/i })).toBeInTheDocument();
  });
  it('shows sign-in, empty and error states', async () => {
    session.mockResolvedValueOnce({ data: { session: null } });
    const first = renderPage();
    expect(await screen.findByText(/sign in to explore/i)).toBeInTheDocument();
    first.unmount();
    vi.stubGlobal('fetch', vi.fn().mockResolvedValueOnce({ ok: true, json: async () => ({ paths: [], next_offset: null }) }).mockResolvedValueOnce({ ok: false, status: 503 }));
    const second = renderPage();
    expect(await screen.findByText(/no reviewed learning paths/i)).toBeInTheDocument();
    second.unmount();
    renderPage();
    await waitFor(() => expect(screen.getByRole('alert')).toHaveTextContent(/unavailable/i));
  });
  it('offers next page after filtered results and clears content on sign out', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValueOnce({ ok: true, json: async () => ({ paths: [], next_offset: 20 }) }));
    renderPage();
    expect(await screen.findByRole('button', { name: /^next$/i })).toBeInTheDocument();
    auth.change('SIGNED_OUT');
    expect(await screen.findByText(/sign in to explore/i)).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /^next$/i })).not.toBeInTheDocument();
  });
});
