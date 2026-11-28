import { afterEach, describe, expect, it, vi } from 'vitest';
import { fetchWithAuth, fetchWithAuthResponse } from '@/admin/lib/api';

vi.mock('@/integrations/supabase/client', () => ({
  supabase: {
    auth: { getSession: async () => ({ data: { session: { access_token: 'fixture-token' } } }) },
  },
}));

afterEach(() => vi.unstubAllGlobals());

describe('authorized admin responses', () => {
  it('returns a raw editorial file response with the session credential', async () => {
    const path = '/api/admin/editorial/render/example/captions.vtt';
    const vtt = 'WEBVTT\n';
    const fetchMock = vi.fn().mockResolvedValue(new Response(vtt, {
      headers: { 'Content-Type': 'text/vtt' },
    }));
    vi.stubGlobal('fetch', fetchMock);

    const response = await fetchWithAuthResponse(path);
    expect(await response.text()).toBe(vtt);
    expect(response.headers.get('content-type')).toBe('text/vtt');
    expect(fetchMock).toHaveBeenCalledWith(expect.stringContaining(path), expect.objectContaining({
      headers: expect.objectContaining({ Authorization: 'Bearer fixture-token' }),
    }));
  });

  it.each(['detail', 'message'])('surfaces the upstream %s field for JSON errors', async (key) => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(Response.json({ [key]: 'Current evidence is required.' }, { status: 409 })));
    await expect(fetchWithAuth('/api/admin/editorial')).rejects.toThrow('Current evidence is required.');
  });
});
