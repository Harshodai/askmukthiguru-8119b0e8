// Exact-host YouTube check. Substring tests (`url.includes('youtube.com')`) also match
// hosts such as `youtube.com.evil.example` or `notyoutube.com`.
const YOUTUBE_HOSTS = new Set(['youtube.com', 'www.youtube.com', 'm.youtube.com', 'youtu.be']);

export function isYouTubeUrl(value: string | null | undefined): boolean {
  if (!value) return false;
  const candidate = /^[a-z][a-z0-9+.-]*:\/\//i.test(value) ? value : `https://${value}`;
  try {
    return YOUTUBE_HOSTS.has(new URL(candidate).hostname.toLowerCase());
  } catch {
    return false; // not a parseable URL, so it cannot point at YouTube
  }
}

/** Adds `t=<whole seconds>s` (floored) to a YouTube watch URL so the link opens at the
 *  clip start. Absent or non-finite start => URL unchanged (never a fabricated `t=0s`).
 *  Non-YouTube URLs are returned as-is. */
export function withYoutubeStart(url: string, startSeconds: number | null | undefined): string {
  if (!isYouTubeUrl(url) || startSeconds == null || !Number.isFinite(startSeconds)) return url;
  try {
    const parsed = new URL(url);
    parsed.searchParams.set('t', `${Math.max(0, Math.floor(startSeconds))}s`);
    return parsed.toString();
  } catch {
    return url;
  }
}
