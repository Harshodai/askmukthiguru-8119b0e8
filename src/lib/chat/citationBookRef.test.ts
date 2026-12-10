import { describe, it, expect } from 'vitest';
import { normalizeCitations, type GroundingState } from './types';

// Why: backend Citation carries chapter + page_number (schemas/__init__.py);
// dropping them made book references impossible to show (spec 11.1).
describe('normalizeCitations book references', () => {
  it('keeps chapter and page_number from the backend', () => {
    const [c] = normalizeCitations([{ url: 'https://example.org/book.pdf', chapter: 'Ch 3', page_number: 42 }]);
    expect(c.chapter).toBe('Ch 3');
    expect(c.pageNumber).toBe(42);
  });

  it('never fabricates them when absent', () => {
    const [c] = normalizeCitations([{ url: 'https://youtu.be/x' }]);
    expect(c.chapter).toBeUndefined();
    expect(c.pageNumber).toBeUndefined();
  });
});

describe('GroundingState contract', () => {
  it('covers every backend ChatResponse.grounding_state value', () => {
    const all: GroundingState[] = [
      'grounded', 'abstained', 'safety_redirect', 'system_error', 'bounded_hypothetical',
      'capability_answer', 'provenance_boundary', 'response_format_capability', 'unverified',
    ];
    expect(new Set(all).size).toBe(9);
  });
});
