import { describe, it, expect } from 'vitest';
import en from '@/locales/en.json';

// Why: spec 11.4 / 26.7 - voice copy must reflect the real transport. Voice mode
// is turn-based (browser speech recognition or a recorded clip sent for
// transcription), not live or "communion"; and the "thinking" line must not
// claim a retrieval step it cannot know happened.
describe('voice copy does not overclaim', () => {
  const v = en.voice as Record<string, string>;
  it.each(['subtitle', 'hearingYou', 'speakPrompt', 'thinkingSub', 'statusThinking', 'statusSpeaking'])(
    '%s avoids live/communion/prayer/teaching-alignment claims',
    (key) => {
      expect(v[key]).not.toMatch(/communion|prayer|aligning|imparting|contemplating|The Guru is listening/i);
    },
  );
  it('subtitle describes turn-based behaviour', () => {
    expect(v.subtitle).toMatch(/turn/i);
  });
});
