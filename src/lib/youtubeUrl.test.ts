import { describe, expect, it } from 'vitest';
import { isYouTubeUrl } from './youtubeUrl';

describe('isYouTubeUrl', () => {
  it('accepts real YouTube hosts with or without a scheme', () => {
    expect(isYouTubeUrl('https://www.youtube.com/watch?v=abc')).toBe(true);
    expect(isYouTubeUrl('youtu.be/abc')).toBe(true);
    expect(isYouTubeUrl('https://m.youtube.com/x')).toBe(true);
  });

  it('rejects lookalike hosts that a substring check would accept', () => {
    expect(isYouTubeUrl('https://youtube.com.evil.example/x')).toBe(false);
    expect(isYouTubeUrl('https://notyoutube.com/x')).toBe(false);
    expect(isYouTubeUrl('https://example.com/?u=youtube.com')).toBe(false);
  });

  it('returns false for empty or unparseable input', () => {
    expect(isYouTubeUrl(undefined)).toBe(false);
    expect(isYouTubeUrl('')).toBe(false);
    expect(isYouTubeUrl('https://')).toBe(false);
  });
});
