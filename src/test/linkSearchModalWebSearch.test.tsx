import { afterEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen } from '@testing-library/react';
import { LinkSearchModal } from '@/components/chat/LinkSearchModal';
import type { Citation } from '@/lib/chat/types';

const citation = { url: 'https://example.org/v', title: 'T' } as Citation;
const inspect = { ok: true, status: 200, json: async () => ({ title: 'T', chunks: [], total_chunks: 0 }) };

afterEach(() => { vi.unstubAllGlobals(); vi.restoreAllMocks(); });

async function search(response: object) {
  vi.stubGlobal('fetch', vi.fn().mockResolvedValueOnce(inspect).mockResolvedValueOnce(response));
  render(<LinkSearchModal isOpen onClose={() => {}} citation={citation} />);
  fireEvent.click(await screen.findByRole('button', { name: /search related teachings/i }));
  fireEvent.change(screen.getByPlaceholderText(/search related teachings across/i), { target: { value: 'peace' } });
  fireEvent.click(screen.getByRole('button', { name: /^search$/i }));
}

describe('related teaching search', () => {
  it('announces temporary unavailability without showing empty results', async () => {
    await search({ ok: false, status: 503 });
    expect(await screen.findByRole('alert')).toHaveTextContent(/temporarily unavailable/i);
    expect(screen.queryByText(/no related teachings found/i)).toBeNull();
  });

  it('renders a successful search result', async () => {
    await search({ ok: true, status: 200, json: async () => ({ results: [{ title: 'A teaching', text: 'A passage', source_url: 'https://example.org' }] }) });
    expect(await screen.findByText('A teaching')).toBeInTheDocument();
    expect(screen.queryByRole('alert')).toBeNull();
  });

  it('distinguishes a successful empty search', async () => {
    await search({ ok: true, status: 200, json: async () => ({ results: [] }) });
    expect(await screen.findByRole('status')).toHaveTextContent(/no related teachings found/i);
  });
});
