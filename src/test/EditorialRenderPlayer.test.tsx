import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { render, screen, fireEvent, waitFor, act } from "@testing-library/react";
import { EditorialRenderPlayer, type CaptionManifest } from "@/admin/components/EditorialRenderPlayer";

const mockFetchWithAuthResponse = vi.fn();

vi.mock("@/admin/lib/api", () => ({
  fetchWithAuthResponse: (...args: unknown[]) => mockFetchWithAuthResponse(...args),
}));

const sampleManifest: CaptionManifest = {
  job_id: "job-1",
  script_id: "scr-1",
  job_kind: "sequence",
  sequence_digest: "a".repeat(64),
  format: "vtt",
  total_duration_ms: 2500,
  caption_status: "partial",
  cue_count: 1,
  segments: [
    {
      position: 0,
      evidence_id: "ev-a",
      source_id: "src-a",
      speaker: "preethaji",
      language: "en",
      source_start_time_ms: 200,
      source_end_time_ms: 2200,
      requested_start_time_ms: 250,
      requested_end_time_ms: 1250,
      output_start_ms: 0,
      output_end_ms: 1000,
      is_clipped: true,
      caption_coverage: "cue_backed",
      missing_reason: null,
      missing_ranges: [],
      cue_count: 1,
    },
    {
      position: 1,
      evidence_id: "ev-b",
      source_id: "src-b",
      speaker: "krishnaji",
      language: "en",
      source_start_time_ms: 300,
      source_end_time_ms: 2500,
      requested_start_time_ms: 500,
      requested_end_time_ms: 2000,
      output_start_ms: 1000,
      output_end_ms: 2500,
      is_clipped: true,
      caption_coverage: "missing",
      missing_reason: "clipped_range_requires_cue_timestamps",
      missing_ranges: [
        {
          source_start_time_ms: 500,
          source_end_time_ms: 2000,
          output_start_ms: 1000,
          output_end_ms: 2500,
        },
      ],
      cue_count: 0,
    },
  ],
  cues: [
    {
      cue_index: 0,
      segment_position: 0,
      evidence_id: "ev-a",
      source_id: "src-a",
      speaker: "preethaji",
      language: "en",
      source_start_time_ms: 250,
      source_end_time_ms: 1250,
      output_start_ms: 0,
      output_end_ms: 1000,
      text: "Observe without division.",
      precision: "cue_backed",
    },
  ],
  missing_segments: [
    {
      position: 1,
      evidence_id: "ev-b",
      caption_coverage: "missing",
      missing_reason: "clipped_range_requires_cue_timestamps",
      missing_ranges: [
        {
          source_start_time_ms: 500,
          source_end_time_ms: 2000,
          output_start_ms: 1000,
          output_end_ms: 2500,
        },
      ],
    },
  ],
};

describe("EditorialRenderPlayer accessible playback and captions", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.stubGlobal("URL", {
      createObjectURL: vi.fn((_blob: Blob) => `blob:mock-${Math.random()}`),
      revokeObjectURL: vi.fn(),
    });
  });

  afterEach(() => {
    vi.useRealTimers();
    vi.unstubAllGlobals();
  });

  it.each(['denial', 'timeout', 'unexpected response'])("clears an idle preview on authorization %s", async (failure) => {
    let checks = 0;
    mockFetchWithAuthResponse.mockImplementation(async (path: string) => {
      if (path.endsWith('/authorization')) {
        checks += 1;
        if (checks <= 2) return { status: 204, redirected: false };
        if (failure === 'timeout') return new Promise(() => {});
        if (failure === 'unexpected response') return { status: 200, redirected: false };
        throw new Error('withdrawn');
      }
      if (path.endsWith('/captions?format=json')) return { json: async () => sampleManifest };
      return { blob: async () => new Blob(['fixture']) };
    });
    vi.useFakeTimers();
    await act(async () => { render(<EditorialRenderPlayer projectId="proj-1" renderId="job-1" />); });
    expect(screen.getByTestId('editorial-preview-video')).toBeInTheDocument();
    await act(async () => { await vi.advanceTimersByTimeAsync(30_000); });
    expect(screen.getByTestId('editorial-preview-video')).toBeInTheDocument();
    await act(async () => { await vi.advanceTimersByTimeAsync(failure === 'timeout' ? 40_000 : 30_000); });
    expect(screen.queryByTestId('editorial-preview-video')).toBeNull();
    expect(screen.queryByTestId('active-caption-readout')).toBeNull();
    expect(screen.queryByRole('button', { name: /download captions webvtt/i })).toBeNull();
    expect(screen.getByRole('alert')).toHaveTextContent('authorization is unavailable');
    expect(URL.revokeObjectURL).toHaveBeenCalledTimes(2);
    expect(mockFetchWithAuthResponse.mock.calls.filter(([path]) => path.endsWith('/artifact'))).toHaveLength(1);
    expect(mockFetchWithAuthResponse.mock.calls.find(([path]) => path.endsWith('/authorization'))?.[1]).toMatchObject({ cache: 'no-store', redirect: 'error' });
  });

  it('clears expired media on resume before a pending authorization can complete', async () => {
    let resolveCheck: (value: unknown) => void = () => {};
    let resolveCheckStarted = false;
    mockFetchWithAuthResponse.mockImplementation(async (path: string) => {
      if (path.endsWith('/authorization')) {
        if (!resolveCheckStarted) { resolveCheckStarted = true; return { status: 204, redirected: false }; }
        return new Promise((resolve) => { resolveCheck = resolve; });
      }
      if (path.endsWith('/captions?format=json')) return { json: async () => sampleManifest };
      return { blob: async () => new Blob(['fixture']) };
    });
    vi.useFakeTimers();
    await act(async () => { render(<EditorialRenderPlayer projectId="proj-1" renderId="job-1" />); });
    await act(async () => { await vi.advanceTimersByTimeAsync(30_000); });
    act(() => { window.dispatchEvent(new Event('pageshow')); });
    expect(screen.queryByTestId('editorial-preview-video')).toBeNull();
    await act(async () => { resolveCheck({ status: 204, redirected: false }); });
    expect(screen.queryByTestId('editorial-preview-video')).toBeNull();
    expect(screen.getByRole('alert')).toHaveTextContent('authorization is unavailable');
  });

  it('does not expose media when authorization is withdrawn during body transfer', async () => {
    let finishVideo: (blob: Blob) => void = () => {};
    const videoBody = new Promise<Blob>((resolve) => { finishVideo = resolve; });
    mockFetchWithAuthResponse.mockImplementation(async (path: string) => {
      if (path.endsWith('/artifact')) return { blob: () => videoBody };
      if (path.endsWith('/authorization')) throw new Error('withdrawn');
      if (path.endsWith('/captions?format=json')) return { json: async () => sampleManifest };
      return { blob: async () => new Blob(['fixture']) };
    });
    render(<EditorialRenderPlayer projectId="proj-1" renderId="job-1" />);
    await act(async () => { finishVideo(new Blob(['video'])); });
    expect(await screen.findByRole('alert')).toHaveTextContent('withdrawn');
    expect(screen.queryByTestId('editorial-preview-video')).toBeNull();
    expect(URL.createObjectURL).not.toHaveBeenCalled();
  });

  it("renders accessible controls, toggles captions, surfaces missing coverage, and navigates segments", async () => {
    mockFetchWithAuthResponse.mockImplementation(async (path: string) => {
      if (path.endsWith('/authorization')) return { status: 204, redirected: false };
      if (path.endsWith("/artifact")) {
        return { blob: async () => new Blob(["mp4"], { type: "video/mp4" }) };
      }
      if (path.endsWith("/captions")) {
        return {
          blob: async () =>
            new Blob(["WEBVTT\n\n00:00:00.000 --> 00:00:01.000\n<v preethaji>Observe without division.</v>\n"], {
              type: "text/vtt",
            }),
        };
      }
      if (path.endsWith("/captions?format=json")) {
        return { json: async () => sampleManifest };
      }
      throw new Error(`Unexpected path: ${path}`);
    });

    render(<EditorialRenderPlayer projectId="proj-1" renderId="job-1" />);

    const video = await screen.findByTestId("editorial-preview-video");
    expect(video.querySelector("track[kind='captions']")).not.toBeNull();

    expect(screen.getByTestId("caption-coverage-badge")).toHaveTextContent("Captions: partial coverage");
    expect(screen.getByTestId("missing-caption-coverage")).toHaveTextContent("clipped_range_requires_cue_timestamps");
    expect(screen.getByTestId("active-caption-readout")).toHaveTextContent("Observe without division.");

    // Toggle captions off and back on via accessible button.
    const captionToggle = screen.getByRole("button", { name: /toggle captions/i });
    expect(captionToggle).toHaveAttribute("aria-pressed", "true");
    fireEvent.click(captionToggle);
    expect(captionToggle).toHaveAttribute("aria-pressed", "false");
    expect(screen.queryByTestId("active-caption-readout")).toBeNull();
    fireEvent.click(captionToggle);
    expect(captionToggle).toHaveAttribute("aria-pressed", "true");

    // Navigate to segment #2 (missing caption coverage) via Next Segment button.
    const nextBtn = screen.getByRole("button", { name: /next segment/i });
    fireEvent.click(nextBtn);
    await waitFor(() => {
      expect(screen.getByTestId("active-caption-readout")).toHaveTextContent(
        "No source-backed caption cue for this clipped range (ev-b).",
      );
      expect(screen.getByTestId("segment-live-announcement")).toHaveTextContent(
        "Jumped to segment 2 of 2: krishnaji, 1.00s to 2.50s",
      );
    });

    // Keyboard shortcut 'c' toggles captions on the player container.
    const player = screen.getByRole("region", { name: /editorial render preview player/i });
    fireEvent.keyDown(player, { key: "c" });
    expect(captionToggle).toHaveAttribute("aria-pressed", "false");
  });

  it("surfaces authorization denial errors cleanly without crashing", async () => {
    mockFetchWithAuthResponse.mockRejectedValue(
      new Error("API error: 422 Current preview grant unavailable"),
    );

    render(<EditorialRenderPlayer projectId="proj-1" renderId="job-denied" />);

    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("422");
  });

  it("rechecks captions authorization at download and clears a withdrawn preview", async () => {
    let withdrawn = false;
    mockFetchWithAuthResponse.mockImplementation(async (path: string) => {
      if (path.endsWith('/authorization')) return { status: 204, redirected: false };
      if (path.endsWith('/captions') && withdrawn) throw new Error('Current preview grant unavailable');
      if (path.endsWith('/captions?format=json')) return { json: async () => sampleManifest };
      return { blob: async () => new Blob(['fixture']) };
    });
    render(<EditorialRenderPlayer projectId="proj-1" renderId="job-1" />);
    await screen.findByTestId('editorial-preview-video');
    withdrawn = true;
    fireEvent.click(screen.getByRole('button', { name: /download captions webvtt/i }));
    expect(await screen.findByRole('alert')).toHaveTextContent('Current preview grant unavailable');
    expect(screen.queryByTestId('editorial-preview-video')).toBeNull();
    expect(URL.revokeObjectURL).toHaveBeenCalledTimes(2);
    expect(mockFetchWithAuthResponse.mock.calls.filter(([path]) => path.endsWith('/captions'))).toHaveLength(2);
  });

  it("downloads a freshly authorized VTT rather than the preview blob", async () => {
    mockFetchWithAuthResponse.mockImplementation(async (path: string) => {
      if (path.endsWith('/authorization')) return { status: 204, redirected: false };
      if (path.endsWith('/captions?format=json')) return { json: async () => sampleManifest };
      return { blob: async () => new Blob(['fixture']) };
    });
    const click = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {});
    render(<EditorialRenderPlayer projectId="proj-1" renderId="job-1" />);
    await screen.findByTestId('editorial-preview-video');
    fireEvent.click(screen.getByRole('button', { name: /download captions webvtt/i }));
    await waitFor(() => expect(click).toHaveBeenCalledOnce());
    expect(mockFetchWithAuthResponse.mock.calls.filter(([path]) => path.endsWith('/captions'))).toHaveLength(2);
    click.mockRestore();
  });

  it.each(['switch', 'close'])("ignores stale download success and denial after %s", async (action) => {
    const pending: Array<{ resolve: (value: unknown) => void; reject: (reason: Error) => void }> = [];
    let captionRequests = 0;
    mockFetchWithAuthResponse.mockImplementation(async (path: string) => {
      if (path.endsWith('/authorization')) return { status: 204, redirected: false };
      if (path.endsWith('/captions?format=json')) return { json: async () => sampleManifest };
      if (path.includes('/job-1/captions') && ++captionRequests > 1) {
        return new Promise((resolve, reject) => { pending.push({ resolve, reject }); });
      }
      return { blob: async () => new Blob(['fixture']) };
    });
    const click = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {});
    const view = render(<EditorialRenderPlayer projectId="proj-1" renderId="job-1" onClose={() => {}} />);
    await screen.findByTestId('editorial-preview-video');
    fireEvent.click(screen.getByRole('button', { name: /download captions webvtt/i }));
    fireEvent.click(screen.getByRole('button', { name: /download captions webvtt/i }));
    if (action === 'switch') {
      view.rerender(<EditorialRenderPlayer projectId="proj-1" renderId="job-2" onClose={() => {}} />);
      await screen.findByTestId('editorial-preview-video');
    } else {
      fireEvent.click(screen.getByRole('button', { name: /close preview/i }));
    }
    await act(async () => {
      pending[0].reject(new Error('stale denial'));
      pending[1].resolve({ blob: async () => new Blob(['stale']) });
    });
    expect(click).not.toHaveBeenCalled();
    expect(screen.queryByText('stale denial')).toBeNull();
    if (action === 'switch') expect(screen.getByTestId('editorial-preview-video')).toBeInTheDocument();
    click.mockRestore();
  });
});
