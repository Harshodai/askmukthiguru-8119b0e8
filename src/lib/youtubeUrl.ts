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
