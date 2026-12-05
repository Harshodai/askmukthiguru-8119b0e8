import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Captions, ChevronLeft, ChevronRight, Download, Pause, Play, X } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { fetchWithAuthResponse } from "@/admin/lib/api";

export interface CaptionCue {
  cue_index: number;
  segment_position: number;
  evidence_id: string;
  source_id: string;
  speaker: string;
  language: string;
  source_start_time_ms: number;
  source_end_time_ms: number;
  output_start_ms: number;
  output_end_ms: number;
  text: string;
  precision: "cue_backed" | "passage";
}

export interface CaptionSegmentCoverage {
  position: number;
  evidence_id: string;
  source_id: string;
  speaker: string;
  language: string;
  source_start_time_ms: number;
  source_end_time_ms: number;
  requested_start_time_ms: number;
  requested_end_time_ms: number;
  output_start_ms: number;
  output_end_ms: number;
  is_clipped: boolean;
  caption_coverage: "cue_backed" | "passage" | "partial" | "missing";
  missing_reason?: string | null;
  missing_ranges?: Array<{
    source_start_time_ms: number;
    source_end_time_ms: number;
    output_start_ms: number;
    output_end_ms: number;
  }>;
  cue_count: number;
}

export interface CaptionManifest {
  job_id: string;
  script_id: string;
  job_kind: "single" | "sequence";
  sequence_digest?: string | null;
  format: "vtt";
  total_duration_ms: number;
  caption_status: "complete" | "partial" | "missing";
  cue_count: number;
  segments: CaptionSegmentCoverage[];
  cues: CaptionCue[];
  missing_segments: Array<{
    position: number;
    evidence_id: string;
    caption_coverage: "partial" | "missing";
    missing_reason?: string | null;
    missing_ranges: Array<{
      source_start_time_ms: number;
      source_end_time_ms: number;
      output_start_ms: number;
      output_end_ms: number;
    }>;
  }>;
}

interface EditorialRenderPlayerProps {
  projectId: string;
  renderId: string;
  onClose?: () => void;
}

const PREVIEW_RECHECK_MS = 30_000;
const PREVIEW_CHECK_TIMEOUT_MS = 10_000;

function formatSeconds(ms: number): string {
  return `${(ms / 1000).toFixed(2)}s`;
}

export function EditorialRenderPlayer({ projectId, renderId, onClose }: EditorialRenderPlayerProps) {
  const videoRef = useRef<HTMLVideoElement | null>(null);
  const trackRef = useRef<HTMLTrackElement | null>(null);
  const downloadGeneration = useRef(0);
  const invalidateRef = useRef<(message: string) => void>(() => {});

  const [videoUrl, setVideoUrl] = useState<string | null>(null);
  const [vttUrl, setVttUrl] = useState<string | null>(null);
  const [manifest, setManifest] = useState<CaptionManifest | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  const [isPlaying, setIsPlaying] = useState(false);
  const [captionsEnabled, setCaptionsEnabled] = useState(true);
  const [currentTimeMs, setCurrentTimeMs] = useState(0);
  const [announcement, setAnnouncement] = useState("");
  const lastAnnouncedSegRef = useRef<number | null>(null);

  useEffect(() => {
    let active = true;
    const objectUrls: string[] = [];
    let pollTimer: number | undefined;
    let timeoutTimer: number | undefined;
    let controller: AbortController | undefined;
    let authorizedAt: number | null = null;

    function invalidatePreview(message: string) {
      if (!active) return;
      active = false;
      downloadGeneration.current += 1;
      controller?.abort();
      window.clearTimeout(pollTimer);
      const video = videoRef.current;
      if (video) {
        if (!video.paused) video.pause();
        video.removeAttribute("src");
      }
      for (const url of objectUrls.splice(0)) URL.revokeObjectURL(url);
      setVideoUrl(null);
      setVttUrl(null);
      setManifest(null);
      setLoading(false);
      setError(message);
    }
    invalidateRef.current = invalidatePreview;

    async function authorizePreview() {
      controller = new AbortController();
      const startedAt = Date.now();
      try {
        const response = await Promise.race([
          fetchWithAuthResponse(`/api/editorial/projects/${encodeURIComponent(projectId)}/renders/${encodeURIComponent(renderId)}/authorization`, { signal: controller.signal, cache: "no-store", redirect: "error" }),
          new Promise<never>((_, reject) => {
            timeoutTimer = window.setTimeout(() => reject(new Error("Preview authorization could not be checked.")), PREVIEW_CHECK_TIMEOUT_MS);
          }),
        ]);
        if (response.status !== 204 || response.redirected || Date.now() - startedAt >= PREVIEW_CHECK_TIMEOUT_MS) throw new Error("Unexpected authorization response.");
      } finally {
        window.clearTimeout(timeoutTimer);
      }
    }

    async function recheckPreview() {
      try {
        await authorizePreview();
        if (active) {
          authorizedAt = Date.now();
          pollTimer = window.setTimeout(() => void recheckPreview(), PREVIEW_RECHECK_MS);
        }
      } catch {
        invalidatePreview("Preview authorization is unavailable. Close and reopen the preview to try again.");
      }
    }

    function checkResumedPreview() {
      if (authorizedAt !== null && Date.now() - authorizedAt >= PREVIEW_RECHECK_MS) {
        invalidatePreview("Preview authorization is unavailable. Close and reopen the preview to try again.");
      }
    }
    const onVisibilityChange = () => {
      if (!document.hidden) checkResumedPreview();
    };
    document.addEventListener("visibilitychange", onVisibilityChange);
    window.addEventListener("pageshow", checkResumedPreview);

    async function loadPreview() {
      setLoading(true);
      setError(null);
      setVideoUrl(null);
      setVttUrl(null);
      setManifest(null);
      setCurrentTimeMs(0);
      lastAnnouncedSegRef.current = null;

      try {
        const base = `/api/editorial/projects/${projectId}/renders/${renderId}`;
        const [videoRes, vttRes, jsonRes] = await Promise.all([
          fetchWithAuthResponse(`${base}/artifact`),
          fetchWithAuthResponse(`${base}/captions`),
          fetchWithAuthResponse(`${base}/captions?format=json`),
        ]);
        const [videoBlob, vttBlob, manifestJson] = await Promise.all([
          videoRes.blob(),
          vttRes.blob(),
          jsonRes.json() as Promise<CaptionManifest>,
        ]);
        if (!active) return;
        await authorizePreview();
        if (!active) return;
        const nextVideoUrl = URL.createObjectURL(videoBlob);
        const nextVttUrl = URL.createObjectURL(new Blob([vttBlob], { type: "text/vtt" }));
        objectUrls.push(nextVideoUrl, nextVttUrl);
        setVideoUrl(nextVideoUrl);
        setVttUrl(nextVttUrl);
        setManifest(manifestJson);
        authorizedAt = Date.now();
        pollTimer = window.setTimeout(() => void recheckPreview(), PREVIEW_RECHECK_MS);
      } catch (e) {
        if (!active) return;
        setError(e instanceof Error ? e.message : "Failed to load editorial media preview.");
      } finally {
        if (active) setLoading(false);
      }
    }

    void loadPreview();
    return () => {
      active = false;
      downloadGeneration.current += 1;
      controller?.abort();
      invalidateRef.current = () => {};
      document.removeEventListener("visibilitychange", onVisibilityChange);
      window.removeEventListener("pageshow", checkResumedPreview);
      window.clearTimeout(pollTimer);
      window.clearTimeout(timeoutTimer);
      for (const url of objectUrls) {
        URL.revokeObjectURL(url);
      }
    };
  }, [projectId, renderId]);

  useEffect(() => {
    const video = videoRef.current;
    if (!video?.textTracks || video.textTracks.length === 0) return;
    for (let i = 0; i < video.textTracks.length; i += 1) {
      video.textTracks[i].mode = captionsEnabled ? "showing" : "hidden";
    }
  }, [captionsEnabled, vttUrl]);

  const activeSegmentIndex = useMemo(() => {
    if (!manifest || manifest.segments.length === 0) return -1;
    const idx = manifest.segments.findIndex(
      (seg) => currentTimeMs >= seg.output_start_ms && currentTimeMs < seg.output_end_ms,
    );
    if (idx !== -1) return idx;
    if (currentTimeMs >= (manifest.total_duration_ms || 0)) {
      return manifest.segments.length - 1;
    }
    return 0;
  }, [manifest, currentTimeMs]);

  const activeSegment =
    activeSegmentIndex >= 0 && manifest ? manifest.segments[activeSegmentIndex] : null;

  const activeCue = useMemo(() => {
    if (!manifest || !captionsEnabled) return null;
    return (
      manifest.cues.find(
        (cue) => currentTimeMs >= cue.output_start_ms && currentTimeMs < cue.output_end_ms,
      ) ?? null
    );
  }, [manifest, captionsEnabled, currentTimeMs]);

  useEffect(() => {
    if (!manifest || !activeSegment) return;
    if (lastAnnouncedSegRef.current === activeSegment.position) return;
    lastAnnouncedSegRef.current = activeSegment.position;
    setAnnouncement(
      `Segment ${activeSegment.position + 1} of ${manifest.segments.length}: ${activeSegment.speaker}, ${formatSeconds(activeSegment.output_start_ms)} to ${formatSeconds(activeSegment.output_end_ms)}`,
    );
  }, [manifest, activeSegment]);

  const togglePlay = useCallback(async () => {
    const video = videoRef.current;
    if (!video) return;
    if (video.paused) {
      try {
        await video.play();
        setIsPlaying(true);
      } catch {
        setIsPlaying(false);
      }
    } else {
      video.pause();
      setIsPlaying(false);
    }
  }, []);

  const toggleCaptions = useCallback(() => {
    setCaptionsEnabled((prev) => !prev);
  }, []);

  const jumpToSegment = useCallback(
    (index: number) => {
      if (!manifest || index < 0 || index >= manifest.segments.length) return;
      const seg = manifest.segments[index];
      const video = videoRef.current;
      if (video) {
        video.currentTime = seg.output_start_ms / 1000;
      }
      setCurrentTimeMs(seg.output_start_ms);
      lastAnnouncedSegRef.current = seg.position;
      setAnnouncement(
        `Jumped to segment ${seg.position + 1} of ${manifest.segments.length}: ${seg.speaker}, ${formatSeconds(seg.output_start_ms)} to ${formatSeconds(seg.output_end_ms)}`,
      );
    },
    [manifest],
  );

  const handleContainerKeyDown = (event: React.KeyboardEvent<HTMLElement>) => {
    const tag = (event.target as HTMLElement | null)?.tagName;
    if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") return;
    if (event.key === "c" || event.key === "C") {
      event.preventDefault();
      toggleCaptions();
      return;
    }
    if (tag === "BUTTON") return;
    if (event.key === " " || event.key === "k" || event.key === "K") {
      event.preventDefault();
      void togglePlay();
    } else if (event.key === "ArrowLeft") {
      event.preventDefault();
      if (manifest && manifest.segments.length > 1) {
        jumpToSegment(Math.max(0, activeSegmentIndex - 1));
      } else if (videoRef.current) {
        videoRef.current.currentTime = Math.max(0, videoRef.current.currentTime - 5);
      }
    } else if (event.key === "ArrowRight") {
      event.preventDefault();
      if (manifest && manifest.segments.length > 1) {
        jumpToSegment(Math.min(manifest.segments.length - 1, activeSegmentIndex + 1));
      } else if (videoRef.current) {
        videoRef.current.currentTime = videoRef.current.currentTime + 5;
      }
    }
  };

  const downloadVtt = async () => {
    const generation = ++downloadGeneration.current;
    try {
      const response = await fetchWithAuthResponse(`/api/editorial/projects/${projectId}/renders/${renderId}/captions`);
      const blob = await response.blob();
      if (generation !== downloadGeneration.current) return;
      const url = URL.createObjectURL(blob);
      const link = document.createElement("a");
      link.href = url;
      link.download = `editorial-${renderId}.vtt`;
      link.click();
      window.setTimeout(() => URL.revokeObjectURL(url), 1000);
    } catch (e) {
      if (generation !== downloadGeneration.current) return;
      invalidateRef.current(e instanceof Error ? e.message : "Failed to download captions.");
    }
  };

  const primaryLanguage = manifest?.segments[0]?.language || "en";

  return (
    <section
      aria-label="Editorial render preview player"
      tabIndex={0}
      onKeyDown={handleContainerKeyDown}
      className="mt-2 rounded-md border bg-background p-3 space-y-3 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
    >
      <div className="flex items-center justify-between gap-2">
        <div className="flex items-center gap-2">
          <span className="text-xs font-medium">Authorized Preview & Captions</span>
          {manifest && (
            <Badge
              variant={manifest.caption_status === "complete" ? "secondary" : "outline"}
              data-testid="caption-coverage-badge"
            >
              {manifest.caption_status === "complete"
                ? "Captions: complete"
                : manifest.caption_status === "partial"
                  ? "Captions: partial coverage"
                  : "Captions: missing"}
            </Badge>
          )}
        </div>
        {onClose && (
          <Button
            type="button"
            variant="ghost"
            size="sm"
            aria-label="Close preview player"
            onClick={() => { downloadGeneration.current += 1; onClose(); }}
          >
            <X className="h-3.5 w-3.5" />
          </Button>
        )}
      </div>

      {loading && (
        <p className="text-xs text-muted-foreground" role="status">
          Loading authorized preview and captions...
        </p>
      )}

      {error && (
        <div
          role="alert"
          className="rounded border border-destructive/40 bg-destructive/10 px-3 py-2 text-xs text-destructive"
        >
          {error}
        </div>
      )}

      {!loading && !error && videoUrl && (
        <>
          <video
            ref={videoRef}
            controls
            playsInline
            src={videoUrl}
            data-testid="editorial-preview-video"
            aria-label="Editorial render video player"
            className="w-full max-h-72 rounded bg-black object-contain"
            onPlay={() => setIsPlaying(true)}
            onPause={() => setIsPlaying(false)}
            onEnded={() => setIsPlaying(false)}
            onTimeUpdate={(e) => {
              setCurrentTimeMs(Math.round(e.currentTarget.currentTime * 1000));
            }}
          >
            {vttUrl && (
              <track
                ref={trackRef}
                kind="captions"
                src={vttUrl}
                srcLang={primaryLanguage}
                label="Source-backed captions"
                default
              />
            )}
          </video>

          <div className="flex flex-wrap items-center gap-2" role="group" aria-label="Playback and caption controls">
            <Button
              type="button"
              variant="outline"
              size="sm"
              aria-label={isPlaying ? "Pause preview" : "Play preview"}
              aria-pressed={isPlaying}
              onClick={() => void togglePlay()}
            >
              {isPlaying ? <Pause className="h-3.5 w-3.5 mr-1" /> : <Play className="h-3.5 w-3.5 mr-1" />}
              {isPlaying ? "Pause" : "Play"}
            </Button>
            <Button
              type="button"
              variant={captionsEnabled ? "secondary" : "outline"}
              size="sm"
              aria-label="Toggle captions"
              aria-pressed={captionsEnabled}
              onClick={toggleCaptions}
            >
              <Captions className="h-3.5 w-3.5 mr-1" />
              {captionsEnabled ? "Captions On" : "Captions Off"}
            </Button>
            {manifest && manifest.segments.length > 1 && (
              <>
                <Button
                  type="button"
                  variant="outline"
                  size="sm"
                  aria-label="Previous segment"
                  disabled={activeSegmentIndex <= 0}
                  onClick={() => jumpToSegment(activeSegmentIndex - 1)}
                >
                  <ChevronLeft className="h-3.5 w-3.5 mr-1" />
                  Prev Segment
                </Button>
                <Button
                  type="button"
                  variant="outline"
                  size="sm"
                  aria-label="Next segment"
                  disabled={activeSegmentIndex >= manifest.segments.length - 1}
                  onClick={() => jumpToSegment(activeSegmentIndex + 1)}
                >
                  Next Segment
                  <ChevronRight className="h-3.5 w-3.5 ml-1" />
                </Button>
              </>
            )}
            {vttUrl && (
              <Button
                type="button"
                variant="outline"
                size="sm"
                aria-label="Download captions WebVTT"
                onClick={() => void downloadVtt()}
              >
                <Download className="h-3.5 w-3.5 mr-1" />
                Download VTT
              </Button>
            )}
          </div>

          {captionsEnabled && (
            <div
              aria-label="Active caption readout"
              data-testid="active-caption-readout"
              className="rounded border bg-muted/40 px-3 py-2 text-xs min-h-[2.5rem]"
            >
              {activeCue ? (
                <p>
                  <span className="font-semibold">{activeCue.speaker}: </span>
                  <span>{activeCue.text}</span>
                </p>
              ) : activeSegment &&
                (activeSegment.caption_coverage === "missing" ||
                  activeSegment.caption_coverage === "partial") ? (
                <p className="text-amber-700 dark:text-amber-300">
                  No source-backed caption cue for this clipped range ({activeSegment.evidence_id}).
                </p>
              ) : (
                <p className="text-muted-foreground">No spoken caption active at {formatSeconds(currentTimeMs)}.</p>
              )}
            </div>
          )}

          {manifest && manifest.missing_segments.length > 0 && (
            <div
              role="status"
              data-testid="missing-caption-coverage"
              className="rounded border border-amber-500/40 bg-amber-500/10 px-3 py-2 text-xs space-y-1"
            >
              <p className="font-medium text-amber-800 dark:text-amber-200">
                Missing or partial caption coverage (no timings invented):
              </p>
              <ul className="list-disc pl-4 space-y-0.5 text-amber-800 dark:text-amber-200">
                {manifest.missing_segments.map((item) => (
                  <li key={`${item.position}-${item.evidence_id}`}>
                    Segment #{item.position + 1} · {item.evidence_id} ({item.caption_coverage}:{" "}
                    {item.missing_reason ?? "uncovered_range"} ·{" "}
                    {item.missing_ranges
                      .map((r) => `${r.output_start_ms}–${r.output_end_ms}ms`)
                      .join(", ")}
                    )
                  </li>
                ))}
              </ul>
            </div>
          )}

          {manifest && manifest.segments.length > 0 && (
            <nav aria-label="Segment navigation" className="space-y-1">
              <p className="text-[11px] font-medium text-muted-foreground">
                Segment Timeline ({manifest.segments.length})
              </p>
              <div className="flex flex-wrap gap-1.5">
                {manifest.segments.map((seg, index) => {
                  const isCurrent = index === activeSegmentIndex;
                  return (
                    <Button
                      key={`${seg.position}-${seg.evidence_id}`}
                      type="button"
                      size="sm"
                      variant={isCurrent ? "default" : "outline"}
                      aria-current={isCurrent ? "true" : undefined}
                      aria-label={`Jump to segment ${seg.position + 1}: ${seg.speaker}, ${seg.output_start_ms} to ${seg.output_end_ms} milliseconds`}
                      onClick={() => jumpToSegment(index)}
                      className="h-auto py-1 px-2 text-[11px]"
                    >
                      #{seg.position + 1} · {seg.speaker} ({seg.output_start_ms}–{seg.output_end_ms}ms ·{" "}
                      {seg.caption_coverage})
                    </Button>
                  );
                })}
              </div>
            </nav>
          )}

          <div className="sr-only" aria-live="polite" data-testid="segment-live-announcement">
            {announcement}
          </div>
        </>
      )}
    </section>
  );
}
