import type { Citation } from './types';

export function safeSourceUrl(url: string | undefined): string | null {
  if (typeof url !== 'string' || !url) return null;
  if (url.startsWith('/api/media/videos/') && !url.includes('\\')) {
    const parsed = new URL(url, 'https://local.invalid');
    return parsed.origin === 'https://local.invalid' && parsed.pathname.startsWith('/api/media/videos/') ? url : null;
  }
  try {
    const parsed = new URL(url);
    return (parsed.protocol === 'https:' || parsed.protocol === 'http:') && parsed.hostname ? url : null;
  } catch { return null; }
}

export function sourceIdentity(c: Citation | undefined): string | null {
  if (!c || typeof c.url !== 'string') return null;
  const canonical = c.url.startsWith('video:') ? c.url : safeSourceUrl(c.url);
  const playback = safeSourceUrl(c.playbackUrl) ?? safeSourceUrl(c.url);
  return canonical && playback ? JSON.stringify([canonical, playback]) : null;
}

export function getYouTubeId(url: string): string | null {
  try {
    const parsed = new URL(url);
    const host = parsed.hostname.toLowerCase().replace(/^www\./, '');
    let id: string | null = null;
    if (host === 'youtu.be') id = parsed.pathname.split('/').filter(Boolean)[0] ?? null;
    else if (host === 'youtube.com') {
      if (parsed.pathname === '/watch') id = parsed.searchParams.get('v');
      if (parsed.pathname.startsWith('/embed/') || parsed.pathname.startsWith('/shorts/')) id = parsed.pathname.split('/')[2] ?? null;
    }
    return id && /^[A-Za-z0-9_-]{11}$/.test(id) ? id : null;
  } catch { return null; }
}

export function isUsableSourceUrl(url: string): boolean {
  if (url.startsWith('/api/media/videos/')) return safeSourceUrl(url) !== null;
  if (url.startsWith('video:')) return true;
  try {
    const parsed = new URL(url);
    if (!['http:', 'https:'].includes(parsed.protocol) || !parsed.hostname) return false;
    const host = parsed.hostname.toLowerCase().replace(/^www\./, '');
    return (host !== 'youtube.com' && host !== 'youtu.be') || getYouTubeId(url) !== null;
  } catch { return false; }
}

export function resolveDisplayCitations(message: {
  role: string; content: string; citations?: Citation[]; groundingState?: string;
  citationsVerified?: boolean | null; verification?: { passed?: boolean; partial?: boolean } | null;
}): { citations: Citation[]; visibleCitations: Citation[] } {
  const inline: Citation[] = message.role === 'guru'
    ? Array.from(new Set((message.content.match(/https?:\/\/[^\s)"'<>]+/g) ?? []).filter(isUsableSourceUrl))).map((url) => ({ url }))
    : [];
  const citations = message.citations?.length ? message.citations.filter((c) => typeof c?.url === 'string' && isUsableSourceUrl(c.url) && sourceIdentity(c) !== null) : inline;
  const verified = citations.length > 0 && message.citationsVerified === true && message.verification?.passed === true
    && message.verification?.partial !== true && citations.some((c) => Boolean(c.quote || c.textSnippet));
  return { citations, visibleCitations: message.groundingState === 'abstained' && !verified ? [] : citations };
}

export function structuredDisplayCitations(message: Parameters<typeof resolveDisplayCitations>[0]): Citation[] {
  return message.citations?.length ? resolveDisplayCitations(message).visibleCitations : [];
}
