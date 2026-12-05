import { describe, expect, it } from 'vitest';
import { composerReserve, readingScrollTop } from './readingLayout';

describe('chat reading space', () => {
  it('keeps a long growing answer at its beginning', () => {
    expect(readingScrollTop(1800, 600, 400)).toBe(400);
    expect(readingScrollTop(2400, 600, 400)).toBe(400);
  });
  it('reveals short answers without creating a gap', () => {
    expect(readingScrollTop(800, 600, 400)).toBe(200);
  });
  it('reserves the full long-draft dock plus breathing room', () => {
    expect(composerReserve(420)).toBe(444);
    expect(composerReserve(180)).toBe(204);
  });
});