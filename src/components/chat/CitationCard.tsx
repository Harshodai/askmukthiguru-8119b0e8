import React, { useEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { motion, AnimatePresence } from 'framer-motion';
import { Youtube, Play, Clock, Quote, Sprout, ExternalLink, X, BookOpen, Search, Video, Flag, Check, AlertCircle } from 'lucide-react';
import { quoteLang } from '@/lib/quoteLang';
import { isYouTubeUrl, withYoutubeStart } from '@/lib/youtubeUrl';
import { buildCaptionVtt } from '@/lib/captionVtt';
import { Dialog, DialogContent, DialogDescription, DialogTitle } from '@/components/ui/dialog';
import { resolveAttributionLabel } from '@/lib/chat/types';
import { isUnreviewedTranscript } from '@/lib/transcriptStatus';
import { useYouTubeEmbedError } from '@/hooks/useYouTubeEmbedError';
import { BACKEND_URL } from '@/lib/backendUrl';
import { getAccessToken } from '@/lib/chat/auth';

/** Neutral fallback shown only when the citation carries no real speaker —
 *  never a stand-in for an actual teacher's name. */
const FALLBACK_SPEAKER_LABEL = 'Ekam teachings';
// The controlled video dialog is rendered as a sibling of its trigger, so it
// cannot rely on Radix DialogTrigger to remember which citation button opened it.
const citationOpeners = new WeakMap<DiscourseCitation, HTMLElement>();

export interface DiscourseCitation {
  index: number;
  url: string;
  title?: string;
  /** The real speaker from citation data, when known. Never hardcode this. */
  speaker?: string;
  /** Whether the speaker was verified against official teacher voiceprints. */
  speakerVerified?: boolean;
  startTimestamp?: number; // in seconds; 0 is a valid, playable start
  endTimestamp?: number;
  quote?: string;
  /** BCP-47 language of the quote when the clip record says so (NEW-A11Y-5). */
  language?: string;
  /** Backend transcript provenance (`transcript_status`, or first-person `caption_status`).
   *  Absent => rendered as "Auto-transcript"; only an explicit reviewed status hides the label. */
  transcriptStatus?: string;
  channelName?: string;
  /** Clip start minus the backend's 0.25 s playback pad (spec 150–300 ms), floored
   *  at 0. Never seconds of pre-roll: that would play the host before the teacher.
   *  0 is a valid start — only absence means "use startTimestamp". */
  playbackStartSeconds?: number;
  /** Clip end plus the same pad, capped at the video duration. */
  playbackEndSeconds?: number;
  pointId?: string;
  sourceSpanId?: string;
  videoId?: string;
}

interface CitationBadgeProps {
  citation: DiscourseCitation;
  onOpenVideoModal: (citation: DiscourseCitation) => void;
  onOpenSearchModal?: (citation: DiscourseCitation) => void;
  onInspectPassage?: (citation: DiscourseCitation) => void;
}

export const CitationBadge: React.FC<CitationBadgeProps> = ({
  citation,
  onOpenVideoModal,
  onOpenSearchModal,
  onInspectPassage,
}) => {
  const [hovered, setHovered] = useState(false);
  const touchStart = useRef<{ id: number; x: number; y: number } | null>(null);
  const openedByTouch = useRef(false);

  const formatTimestamp = (sec?: number) => {
    if (sec == null) return '00:00';
    const m = Math.floor(sec / 60);
    const s = Math.floor(sec % 60);
    return `${m}:${s < 10 ? '0' : ''}${s}`;
  };

  return (
    <span
      className="relative inline-block select-none align-super"
      onMouseEnter={() => setHovered(true)}
      onMouseLeave={() => setHovered(false)}
    >
      <button
        type="button"
        onPointerDown={(event) => {
          openedByTouch.current = false;
          if (onOpenSearchModal && event.pointerType === 'touch' && event.isPrimary) {
            touchStart.current = { id: event.pointerId, x: event.clientX, y: event.clientY };
          }
        }}
        onPointerCancel={() => { touchStart.current = null; }}
        onPointerUp={(event) => {
          const start = touchStart.current;
          touchStart.current = null;
          if (start?.id !== event.pointerId || !onOpenSearchModal) return;
          if (Math.hypot(event.clientX - start.x, event.clientY - start.y) > 8) return;
          openedByTouch.current = true;
          onOpenSearchModal(citation);
        }}
        onClick={(event) => {
          if (openedByTouch.current && event.detail > 0) return;
          if (onOpenSearchModal) onOpenSearchModal(citation);
          else {
            citationOpeners.set(citation, event.currentTarget);
            // Safari can leave pointer-activated buttons unfocused; focusing the
            // opener gives keyboard users a stable return point after dismissal.
            event.currentTarget.focus({ preventScroll: true });
            onOpenVideoModal(citation);
          }
        }}
        aria-label={`Citation ${citation.index}: ${citation.title}`}
        className="mx-0.5 inline-flex h-9 min-w-9 sm:h-6 sm:min-w-6 items-center justify-center gap-0.5 rounded-md border border-saffron-gold/40 bg-saffron-gold/10 px-1 font-mono text-[10px] font-semibold text-ojas-ink touch-manipulation transition-colors hover:bg-saffron-gold/20 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-1"
      >
        {isYouTubeUrl(citation.url) && (
          <Play className="w-2 h-2 fill-red-600 text-red-600 shrink-0" aria-hidden="true" />
        )}
        <span>{citation.index}</span>
      </button>
      {onInspectPassage && <button type="button" onClick={() => onInspectPassage(citation)}
        aria-label={`Inspect passage ${citation.index}: ${citation.title}`}
        className="inline-flex h-9 w-9 sm:h-6 sm:w-6 items-center justify-center rounded focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring">
        <Search className="h-3 w-3" aria-hidden="true" />
      </button>}
      {onOpenSearchModal && <button
        type="button"
        onClick={(event) => {
          citationOpeners.set(citation, event.currentTarget);
          event.currentTarget.focus({ preventScroll: true });
          onOpenVideoModal(citation);
        }}
        aria-label={`Watch citation ${citation.index}: ${citation.title}`}
        className="inline-flex h-9 w-9 sm:h-6 sm:w-6 items-center justify-center rounded focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
      >
        <Play className="h-3 w-3" aria-hidden="true" />
      </button>}

      {/* Hovercard Preview */}
      <AnimatePresence>
        {hovered && (
          <motion.div
            initial={{ opacity: 0, y: 6, scale: 0.95 }}
            animate={{ opacity: 1, y: 0, scale: 1 }}
            exit={{ opacity: 0, y: 4, scale: 0.96 }}
            transition={{ duration: 0.18 }}
            className="pointer-events-none absolute bottom-full left-1/2 z-50 mb-2 w-72 -translate-x-1/2 rounded-2xl border border-border/50 bg-card/95 p-3 shadow-xl backdrop-blur-xl"
          >
            <div className="flex items-start gap-2.5">
              <div className="flex h-7 w-7 shrink-0 items-center justify-center rounded-lg bg-red-500/10 text-red-500">
                <Youtube className="h-4 w-4" />
              </div>
              <div className="min-w-0 flex-1">
                <p className="line-clamp-1 font-serif text-xs font-semibold text-foreground">
                  {citation.title || 'Sacred Discourse Teaching'}
                </p>
                <div className="mt-0.5 flex items-center gap-2 text-[10px] text-muted-foreground">
                  <span className="flex items-center gap-1 text-ojas-ink">
                    {resolveAttributionLabel(citation) || FALLBACK_SPEAKER_LABEL}
                    {citation.speakerVerified && (
                      <Sprout className="h-2.5 w-2.5 text-saffron-gold" aria-label="Voice verified teacher" />
                    )}
                  </span>
                  {citation.startTimestamp != null && (
                    <span className="flex items-center gap-0.5">
                      <Clock className="h-2.5 w-2.5" /> {formatTimestamp(citation.startTimestamp)}
                    </span>
                  )}
                </div>
              </div>
            </div>

            {citation.quote && (
              <p className="mt-2 line-clamp-2 border-l-2 border-saffron-gold/30 pl-2 font-serif text-[11px] italic text-muted-foreground">
                "{citation.quote}"
              </p>
            )}
            {citation.quote && isUnreviewedTranscript(citation.transcriptStatus) && (
              <p className="mt-1 text-[10px] text-muted-foreground" data-testid="auto-transcript-note">
                Auto-generated transcript, not reviewed
              </p>
            )}

          </motion.div>
        )}
      </AnimatePresence>
    </span>
  );
};

export const DiscourseVideoModal: React.FC<{
  isOpen: boolean;
  onClose: () => void;
  citation: DiscourseCitation | null;
}> = ({ isOpen, onClose, citation }) => {
  const { t } = useTranslation();
  const [showReport, setShowReport] = useState(false);
  const [reportCategory, setReportCategory] = useState<'wrong teacher' | 'wrong topic' | 'cut mid-thought' | 'other'>('wrong teacher');
  const [reportDetails, setReportDetails] = useState('');
  const [reportStatus, setReportStatus] = useState<'idle' | 'submitting' | 'submitted' | 'error'>('idle');
  const [reportErrorKey, setReportErrorKey] = useState<'chat.clipReport.failed' | 'chat.clipReport.signInRequired'>('chat.clipReport.failed');
  const focusReturnTarget = useRef<HTMLElement | null>(null);

  const isDirectVideo = Boolean(
    citation?.url?.includes('/api/media/videos/') ||
    citation?.url?.startsWith('video:') ||
    citation?.url?.endsWith('.mp4') ||
    citation?.url?.endsWith('.webm') ||
    citation?.url?.endsWith('.mov') ||
    citation?.url?.endsWith('.mkv') ||
    (citation as Record<string, unknown> | null)?.source_type === 'direct_video' ||
    (citation as Record<string, unknown> | null)?.sourceType === 'direct_video'
  );

  // The media route lives on the API origin, which is not the page origin on hosted
  // frontends, so relative `/api/...` and `video:<id>` citations are resolved against it.
  let directStreamUrl = '';
  if (isDirectVideo && citation?.url) {
    if (citation.url.startsWith('video:')) {
      const vid = citation.url.replace('video:', '');
      directStreamUrl = `${BACKEND_URL}/api/media/videos/${encodeURIComponent(vid)}`;
    } else if (citation.url.startsWith('/')) {
      directStreamUrl = `${BACKEND_URL}${citation.url}`;
    } else {
      directStreamUrl = citation.url;
    }
  }

  // Video-id extraction and the embed-error hook must run before the null-guard:
  // hooks cannot be conditional or follow an early return.
  let videoId = '';
  try {
    const urlObj = new URL(citation?.url ?? '');
    videoId = urlObj.searchParams.get('v') || urlObj.pathname.replace('/', '');
  } catch {
    videoId = citation?.url ?? '';
  }
  const { embedError, iframeRef, onFrameLoad } = useYouTubeEmbedError(
    !isDirectVideo ? videoId || null : null,
    isOpen && !!citation && !isDirectVideo
  );

  // NEW-A11Y-4 (A11Y-06): a captions track for direct video, built from the stored
  // verbatim quote only. Cue times are source-video seconds, matching the #t= fragment.
  const captionText = citation?.quote ?? '';
  const captionStart = Math.max(0, citation?.playbackStartSeconds ?? citation?.startTimestamp ?? 0);
  const captionEnd = citation?.playbackEndSeconds ?? citation?.endTimestamp ?? 0;
  const [captionUrl, setCaptionUrl] = useState<string | null>(null);
  useEffect(() => {
    if (!isOpen || !isDirectVideo) {
      setCaptionUrl(null);
      return;
    }
    const vtt = buildCaptionVtt(captionText, captionStart, captionEnd);
    if (!vtt) {
      setCaptionUrl(null);
      return;
    }
    const url = URL.createObjectURL(new Blob([vtt], { type: 'text/vtt' }));
    setCaptionUrl(url);
    return () => URL.revokeObjectURL(url);
  }, [isOpen, isDirectVideo, captionText, captionStart, captionEnd]);

  if (!citation) return null;
  // YouTube's embed `start` takes whole seconds. Round UP (ceil) to prevent
  // starting up to 1.0s early into preceding host speech.
  const start = Math.max(0, Math.ceil(citation.playbackStartSeconds ?? citation.startTimestamp ?? 0));
  const rawEnd = citation.playbackEndSeconds ?? citation.endTimestamp;
  // Round DOWN (floor) to prevent playing up to 1.0s past the teacher turn
  // into subsequent host speech.
  const end =
    rawEnd == null ? undefined : Math.floor(rawEnd) > start ? Math.floor(rawEnd) : Math.ceil(rawEnd);
  const endParam = end != null && end > start ? `&end=${end}` : '';
  // A media fragment takes fractional seconds, so the HTML5 player seeks to the exact clip
  // start (already padded by the backend) instead of YouTube's whole-second rounding.
  const exactStart = Math.max(0, citation.playbackStartSeconds ?? citation.startTimestamp ?? 0);
  const exactEnd = citation.playbackEndSeconds ?? citation.endTimestamp;
  const directFragment = `#t=${exactStart.toFixed(3)}${
    exactEnd != null && exactEnd > exactStart ? `,${exactEnd.toFixed(3)}` : ''
  }`;

  const handleReportClip = async (e: React.FormEvent) => {
    e.preventDefault();
    if (reportStatus === 'submitting') return;
    setReportStatus('submitting');
    try {
      // The endpoint is signed-in only: without a bearer it answers 401 for everyone.
      const token = await getAccessToken();
      if (!token) {
        setReportErrorKey('chat.clipReport.signInRequired');
        setReportStatus('error');
        return;
      }
      const pointId = citation.pointId || citation.sourceSpanId || citation.videoId || videoId || 'unknown';
      const res = await fetch(`${BACKEND_URL}/api/feedback/clip-report`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', Authorization: `Bearer ${token}` },
        body: JSON.stringify({
          served_point_id: pointId,
          question: citation.title || 'Discourse clip playback',
          reason: reportDetails ? `${reportCategory}: ${reportDetails}` : reportCategory,
          reason_category: reportCategory,
          video_id: citation.videoId?.slice(0, 64),
        }),
      });
      if (res.ok) {
        setReportStatus('submitted');
      } else {
        setReportErrorKey(res.status === 401 || res.status === 403 ? 'chat.clipReport.signInRequired' : 'chat.clipReport.failed');
        setReportStatus('error');
      }
    } catch {
      setReportErrorKey('chat.clipReport.failed');
      setReportStatus('error');
    }
  };

  return (
    <Dialog open={isOpen} onOpenChange={(open) => !open && onClose()}>
      <DialogContent
        tabIndex={-1}
        onOpenAutoFocus={(event) => {
          // Prefer the exact citation control. The active-element fallback
          // covers the other in-product video launchers.
          const activeTarget = document.activeElement instanceof HTMLElement && document.activeElement !== document.body
            ? document.activeElement
            : null;
          const citationOpener = citationOpeners.get(citation);
          focusReturnTarget.current = citationOpener?.isConnected ? citationOpener : activeTarget;
          citationOpeners.delete(citation);
          event.preventDefault();
          if (event.currentTarget instanceof HTMLElement) {
            event.currentTarget.focus();
          }
        }}
        onCloseAutoFocus={(event) => {
          // This controlled dialog is opened by CitationBadge rather than a
          // Radix DialogTrigger, so restore focus to the actual opener ourselves.
          event.preventDefault();
          focusReturnTarget.current?.focus();
          focusReturnTarget.current = null;
        }}
        className="max-w-2xl overflow-hidden rounded-3xl border-border/50 bg-card/95 p-0 shadow-2xl backdrop-blur-2xl"
      >
        {isDirectVideo ? (
          <div className="relative aspect-video w-full bg-black flex items-center justify-center">
            <video
              controls
              autoPlay
              playsInline
              className="h-full w-full object-contain"
              data-testid="direct-video-player"
              src={`${directStreamUrl}${directFragment}`}
            >
              {captionUrl && (
                <track kind="captions" src={captionUrl} srcLang={quoteLang(citation.language) ?? 'en'} label="Spoken words" default />
              )}
            </video>
          </div>
        ) : embedError ? (
          <div className="flex aspect-video w-full flex-col items-center justify-center gap-1.5 bg-black/95 px-4 text-center">
            <Youtube className="h-6 w-6 text-saffron-gold/70" />
            <p className="text-xs font-medium text-foreground">{t('chat.videoUnavailable')}</p>
            <p className="text-[11px] text-muted-foreground">{t('chat.videoEmbedUnavailable')}</p>
            <a
              href={citation.url}
              target="_blank"
              rel="noopener noreferrer"
              className="mt-1 inline-flex items-center gap-1.5 rounded-full border border-saffron-gold/40 px-3 py-1 text-[11px] text-ojas-ink hover:bg-saffron-gold/15 transition-colors"
            >
              <ExternalLink className="h-3 w-3" />
              Watch on YouTube
            </a>
          </div>
        ) : (
          <div className="relative aspect-video w-full bg-black">
            <iframe
              ref={iframeRef}
              className="h-full w-full"
              // The cross-origin player cannot participate in the parent
              // dialog's keyboard focus management. Keep it out of Tab order;
              // the adjacent Open YouTube link remains the keyboard playback path.
              tabIndex={-1}
              src={`https://www.youtube.com/embed/${videoId}?autoplay=1&cc_load_policy=1&start=${start}${endParam}&enablejsapi=1&origin=${encodeURIComponent(
                typeof window !== 'undefined' ? window.location.origin : '',
              )}`}
              referrerPolicy="strict-origin-when-cross-origin"
              title={citation.title || 'Discourse Video'}
              allow="accelerometer; autoplay; clipboard-write; encrypted-media; gyroscope; picture-in-picture"
              allowFullScreen
              onLoad={onFrameLoad}
            />
          </div>
        )}
        <div className="p-4 sm:p-5">
          <div className="flex items-start justify-between gap-3">
            <div>
              <DialogTitle className="font-serif text-base font-semibold leading-normal tracking-normal text-foreground">
                {citation.title || 'Sacred Discourse'}
              </DialogTitle>
              <DialogDescription className="text-xs text-ojas-ink">
                {resolveAttributionLabel(citation) || FALLBACK_SPEAKER_LABEL}
              </DialogDescription>
            </div>
            {isDirectVideo ? (
              <span className="flex items-center gap-1.5 text-xs font-medium text-ojas-ink bg-ojas/10 px-2.5 py-1 rounded-full border border-ojas/20">
                <Video className="h-3.5 w-3.5" /> Direct Video Recording
              </span>
            ) : (
              <a
                href={withYoutubeStart(citation.url, citation.playbackStartSeconds ?? citation.startTimestamp)}
                target="_blank"
                rel="noopener noreferrer"
                className="flex items-center gap-1 text-xs text-muted-foreground hover:text-foreground"
              >
                Open YouTube <ExternalLink className="h-3 w-3" />
              </a>
            )}
          </div>
          {citation.quote && (
            <div className="mt-3 rounded-xl border border-saffron-gold/20 bg-saffron-gold/5 p-3 text-xs italic text-muted-foreground">
              "{citation.quote}"
              {isUnreviewedTranscript(citation.transcriptStatus) && (
                <span className="ml-2 not-italic text-[10px]" data-testid="auto-transcript-note">(Auto-generated transcript, not reviewed)</span>
              )}
            </div>
          )}

          <div className="mt-3.5 pt-2.5 border-t border-border/40 flex items-center justify-between text-xs text-muted-foreground">
            {!showReport ? (
              <button
                type="button"
                onClick={() => setShowReport(true)}
                className="inline-flex items-center gap-1.5 hover:text-foreground text-muted-foreground transition-colors"
                data-testid="report-clip-trigger"
              >
                <Flag className="h-3 w-3" /> Report clip issue
              </button>
            ) : null}
          </div>

          {showReport && (
            <div className="mt-2.5 rounded-2xl border border-border/50 bg-secondary/30 p-3 space-y-2.5" data-testid="report-clip-form">
              <div className="flex items-center justify-between">
                <span className="font-medium text-xs text-foreground">Report this clip</span>
                <button
                  type="button"
                  onClick={() => {
                    setShowReport(false);
                    setReportStatus('idle');
                  }}
                  aria-label="Close report panel"
                  className="text-muted-foreground hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-1 rounded"
                >
                  <X className="h-3.5 w-3.5" />
                </button>
              </div>

              {reportStatus === 'submitted' ? (
                <div className="flex items-center gap-2 text-xs text-green-500 py-1" data-testid="report-success-msg">
                  <Check className="h-4 w-4" /> Thank you. Your report has been submitted for faculty review.
                </div>
              ) : (
                <form onSubmit={handleReportClip} className="space-y-2.5">
                  <div className="grid grid-cols-2 gap-1.5 text-xs">
                    {(['wrong teacher', 'wrong topic', 'cut mid-thought', 'other'] as const).map((cat) => (
                      <button
                        key={cat}
                        type="button"
                        onClick={() => setReportCategory(cat)}
                        className={`rounded-lg px-2.5 py-1.5 text-left capitalize transition-colors border ${
                          reportCategory === cat
                            ? 'bg-saffron-gold/15 border-saffron-gold text-foreground font-medium'
                            : 'bg-card/50 border-border/50 text-muted-foreground hover:bg-card'
                        }`}
                      >
                        {cat}
                      </button>
                    ))}
                  </div>
                  <input
                    type="text"
                    placeholder="Optional details..."
                    value={reportDetails}
                    onChange={(e) => setReportDetails(e.target.value)}
                    maxLength={500}
                    className="w-full rounded-lg border border-border/50 bg-card/60 px-2.5 py-1.5 text-xs text-foreground placeholder:text-muted-foreground/60 focus:outline-none focus:border-saffron-gold/50"
                  />
                  {reportStatus === 'error' && (
                    <p className="text-[11px] text-destructive-ink flex items-center gap-1">
                      <AlertCircle className="h-3 w-3" /> {t(reportErrorKey)}
                    </p>
                  )}
                  <div className="flex justify-end gap-2 pt-1">
                    <button
                      type="button"
                      onClick={() => setShowReport(false)}
                      className="px-2.5 py-1 text-xs text-muted-foreground hover:text-foreground"
                    >
                      Cancel
                    </button>
                    <button
                      type="submit"
                      disabled={reportStatus === 'submitting'}
                      className="rounded-lg bg-saffron-gold px-3 py-1 text-xs font-medium text-black hover:bg-saffron-gold/90 transition-colors disabled:opacity-50"
                      data-testid="report-clip-submit"
                    >
                      {reportStatus === 'submitting' ? 'Submitting...' : 'Submit Report'}
                    </button>
                  </div>
                </form>
              )}
            </div>
          )}
        </div>
      </DialogContent>
    </Dialog>
  );
};
