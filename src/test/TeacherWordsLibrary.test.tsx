import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, fireEvent, waitFor, within } from '@testing-library/react';
import TeacherWords from '@/pages/TeacherWords';
import {
  fetchTeachingsLibrary,
  queryFirstPerson,
  FirstPersonError,
  type TeachingsLibraryItem,
  type TeachingsLibraryResponse,
} from '@/lib/firstPersonService';

vi.mock('@/lib/firstPersonService', async () => {
  const actual = await vi.importActual<typeof import('@/lib/firstPersonService')>(
    '@/lib/firstPersonService',
  );
  return {
    ...actual,
    queryFirstPerson: vi.fn(),
    fetchTeachingsLibrary: vi.fn(),
  };
});

vi.mock('@/components/layout/PublicShell', () => ({
  PublicShell: ({ children }: { children: React.ReactNode }) => <div>{children}</div>,
}));

vi.mock('@/components/chat/InlineActions', () => ({
  InlineActions: () => null,
  EngagementCard: () => null,
}));

vi.mock('@/lib/chat/auth', () => ({
  getAccessToken: vi.fn().mockResolvedValue(undefined),
}));

const sampleClip: TeachingsLibraryItem = {
  evidence_id: 'ev-valid-1',
  source_id: 'src-valid-1',
  source_url: 'https://www.youtube.com/watch?v=valid123456',
  title: 'Living in the Beautiful State',
  teacher: 'Sri Preethaji',
  speaker_verified: true,
  start_ms: 15000,
  end_ms: 42000,
  duration_ms: 27000,
  excerpt: 'When you live in a beautiful state, intelligence flows effortlessly.',
  pedagogical_role: 'direct',
  concepts: ['beautiful state', 'consciousness'],
  rights_status: 'licensed',
};

function libraryResponse(
  overrides: Partial<TeachingsLibraryResponse> = {},
): TeachingsLibraryResponse {
  return {
    items: [sampleClip],
    total: 1,
    available: true,
    degraded_reason: null,
    ...overrides,
  };
}

describe('TeacherWords — Browse Clip Library (Expansion H)', () => {
  const originalFetch = globalThis.fetch;

  beforeEach(() => {
    vi.mocked(queryFirstPerson).mockReset();
    vi.mocked(fetchTeachingsLibrary).mockReset();
  });

  afterEach(() => {
    globalThis.fetch = originalFetch;
  });

  it('defaults to Ask a Question mode and switches to Browse Clip Library on tab click', async () => {
    vi.mocked(fetchTeachingsLibrary).mockResolvedValue(libraryResponse());

    render(<TeacherWords />);

    const askTab = screen.getByRole('tab', { name: /ask a question/i });
    const libraryTab = screen.getByRole('tab', { name: /browse clip library/i });
    expect(askTab).toHaveAttribute('aria-selected', 'true');
    expect(libraryTab).toHaveAttribute('aria-selected', 'false');
    expect(screen.getByLabelText(/your question/i)).toBeInTheDocument();
    expect(fetchTeachingsLibrary).not.toHaveBeenCalled();

    fireEvent.click(libraryTab);

    expect(libraryTab).toHaveAttribute('aria-selected', 'true');
    expect(askTab).toHaveAttribute('aria-selected', 'false');
    await waitFor(() => {
      expect(fetchTeachingsLibrary).toHaveBeenCalledTimes(1);
    });
    expect(
      await screen.findByText(/When you live in a beautiful state, intelligence flows effortlessly/),
    ).toBeInTheDocument();
  });

  it('renders rich clip metadata, verified pill, timestamp window, concepts, and honest unverified downgrade', async () => {
    const unverifiedClip: TeachingsLibraryItem = {
      ...sampleClip,
      evidence_id: 'ev-unverified-1',
      title: 'Evening Dialogue',
      teacher: 'Sri Krishnaji',
      speaker_verified: false,
      start_ms: 60000,
      end_ms: 125000,
      duration_ms: 65000,
      pedagogical_role: 'insight',
      concepts: ['presence'],
      excerpt: 'Awareness sees thought without dividing itself.',
    };

    vi.mocked(fetchTeachingsLibrary).mockResolvedValue(
      libraryResponse({ items: [sampleClip, unverifiedClip], total: 2 }),
    );

    render(<TeacherWords />);
    fireEvent.click(screen.getByRole('tab', { name: /browse clip library/i }));

    await waitFor(() => {
      expect(screen.getAllByTestId('library-clip-card')).toHaveLength(2);
    });
    const cards = screen.getAllByTestId('library-clip-card');

    // Verified clip
    expect(within(cards[0]).getByText('Sri Preethaji')).toBeInTheDocument();
    expect(within(cards[0]).getByText('Verified speaker')).toBeInTheDocument();
    expect(within(cards[0]).getByText('Living in the Beautiful State')).toBeInTheDocument();
    expect(within(cards[0]).getByText('0:15 – 0:42 (27s)')).toBeInTheDocument();
    expect(within(cards[0]).getByText('beautiful state')).toBeInTheDocument();
    expect(within(cards[0]).getByText('consciousness')).toBeInTheDocument();
    expect(within(cards[0]).getByText('direct')).toBeInTheDocument();

    // Unverified clip never displays bare teacher name and shows honest warning
    expect(within(cards[1]).getByText('Unverified speaker')).toBeInTheDocument();
    expect(within(cards[1]).getByText('shared in Evening Dialogue')).toBeInTheDocument();
    expect(within(cards[1]).queryByText('Sri Krishnaji')).not.toBeInTheDocument();
    expect(within(cards[1]).getByText('1:00 – 2:05 (1m 5s)')).toBeInTheDocument();
  });

  it('sends q, topic, teacher, and pedagogicalRole filters to fetchTeachingsLibrary', async () => {
    vi.mocked(fetchTeachingsLibrary).mockResolvedValue(libraryResponse());

    render(<TeacherWords />);
    fireEvent.click(screen.getByRole('tab', { name: /browse clip library/i }));
    await waitFor(() => {
      expect(fetchTeachingsLibrary).toHaveBeenCalledTimes(1);
    });

    fireEvent.change(screen.getByLabelText(/search keyword/i), {
      target: { value: 'beautiful state' },
    });
    fireEvent.change(screen.getByLabelText(/topic/i), {
      target: { value: 'consciousness' },
    });
    fireEvent.change(screen.getByLabelText(/^teacher$/i), {
      target: { value: 'Sri Preethaji' },
    });
    fireEvent.change(screen.getByLabelText(/pedagogical role/i), {
      target: { value: 'direct' },
    });
    fireEvent.click(screen.getByRole('button', { name: /search clips/i }));

    await waitFor(() => {
      expect(fetchTeachingsLibrary).toHaveBeenLastCalledWith(
        expect.objectContaining({
          q: 'beautiful state',
          topic: 'consciousness',
          teacher: 'Sri Preethaji',
          pedagogicalRole: 'direct',
          limit: 12,
        }),
      );
    });
  });

  it('renders honest degraded alert with degraded_reason and zero fallback clips when available === false', async () => {
    vi.mocked(fetchTeachingsLibrary).mockResolvedValue({
      items: [],
      total: 0,
      available: false,
      degraded_reason: 'vector_store_unavailable',
    });

    render(<TeacherWords />);
    fireEvent.click(screen.getByRole('tab', { name: /browse clip library/i }));

    const alert = await screen.findByRole('alert');
    expect(alert).toHaveTextContent(/clip library unavailable/i);
    expect(alert).toHaveTextContent('vector_store_unavailable');
    expect(screen.queryByTestId('library-clip-card')).not.toBeInTheDocument();
  });

  it('opens DiscourseVideoModal at exact start_ms..end_ms when clicking Watch clip', async () => {
    vi.mocked(fetchTeachingsLibrary).mockResolvedValue(libraryResponse());

    render(<TeacherWords />);
    fireEvent.click(screen.getByRole('tab', { name: /browse clip library/i }));

    const watchBtn = await screen.findByRole('button', { name: /watch clip/i });
    fireEvent.click(watchBtn);

    const dialog = await screen.findByRole('dialog');
    expect(dialog).toBeInTheDocument();
    expect(dialog).toHaveTextContent('Living in the Beautiful State');
    expect(dialog).toHaveTextContent('Sri Preethaji');
    const iframe = dialog.querySelector('iframe');
    expect(iframe).not.toBeNull();
    expect(iframe?.getAttribute('src')).toContain('youtube.com/embed/valid123456');
    expect(iframe?.getAttribute('src')).toContain('start=15');
    expect(iframe?.getAttribute('src')).toContain('end=42');
  });

  it('validates GET /api/teachings/library query params and Zod schema in fetchTeachingsLibrary', async () => {
    const actual = await vi.importActual<typeof import('@/lib/firstPersonService')>(
      '@/lib/firstPersonService',
    );
    const fetchMock = vi.fn().mockResolvedValue(
      new Response(JSON.stringify(libraryResponse()), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      }),
    );
    globalThis.fetch = fetchMock as unknown as typeof fetch;

    const result = await actual.fetchTeachingsLibrary({
      q: 'calm',
      topic: 'peace',
      teacher: 'Sri Preethaji',
      pedagogicalRole: 'direct',
      limit: 10,
    });
    expect(result.available).toBe(true);
    expect(result.items[0].evidence_id).toBe('ev-valid-1');

    const calledUrl = String(fetchMock.mock.calls[0][0]);
    const parsedUrl = new URL(calledUrl, 'http://localhost');
    expect(parsedUrl.pathname).toBe('/api/teachings/library');
    expect(parsedUrl.searchParams.get('q')).toBe('calm');
    expect(parsedUrl.searchParams.get('topic')).toBe('peace');
    expect(parsedUrl.searchParams.get('teacher')).toBe('Sri Preethaji');
    expect(parsedUrl.searchParams.get('pedagogical_role')).toBe('direct');
    expect(parsedUrl.searchParams.get('limit')).toBe('10');

    // Invalid schema throws typed FirstPersonError('invalid_response')
    fetchMock.mockResolvedValueOnce(
      new Response(JSON.stringify({ items: 'bad', total: 'nope' }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      }),
    );
    await expect(actual.fetchTeachingsLibrary()).rejects.toMatchObject({
      name: 'FirstPersonError',
      code: 'invalid_response',
    });

    // HTTP 503 throws FirstPersonError('unavailable')
    fetchMock.mockResolvedValueOnce(new Response('Service Unavailable', { status: 503 }));
    await expect(actual.fetchTeachingsLibrary()).rejects.toBeInstanceOf(FirstPersonError);
  });

  it('shows empty state with Clear filters button when available === true and items is empty, and supports arrow-key tab switching', async () => {
    vi.mocked(fetchTeachingsLibrary).mockResolvedValue(
      libraryResponse({ items: [], total: 0 }),
    );

    render(<TeacherWords />);
    const askTab = screen.getByRole('tab', { name: /ask a question/i });
    fireEvent.keyDown(askTab, { key: 'ArrowRight' });

    const libraryTab = screen.getByRole('tab', { name: /browse clip library/i });
    expect(libraryTab).toHaveAttribute('aria-selected', 'true');
    expect(
      await screen.findByText(/No verified teaching clips matched your filters/i),
    ).toBeInTheDocument();

    fireEvent.change(screen.getByLabelText(/search keyword/i), {
      target: { value: 'unknown phrase' },
    });
    const clearBtn = await screen.findByRole('button', { name: /clear filters/i });
    fireEvent.click(clearBtn);
    await waitFor(() => {
      expect(screen.getByLabelText(/search keyword/i)).toHaveValue('');
    });
  });
});
