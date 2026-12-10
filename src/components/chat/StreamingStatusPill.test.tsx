import { describe, it, expect, vi, afterEach } from 'vitest';
import { act, fireEvent, render, screen } from '@testing-library/react';
import { StreamingStatusPill } from './StreamingStatusPill';

// Why: spec 11.1 forbids fake progress. The pill must only show what the
// backend reported (statusText) and never advance canned stages on a timer
// or invent retrieval numbers.
describe('StreamingStatusPill honesty', () => {
  afterEach(() => vi.useRealTimers());

  it('does not advance fabricated stages while no backend status arrives', () => {
    vi.useFakeTimers();
    render(<StreamingStatusPill visible />);
    const before = screen.getByRole('button').textContent;
    act(() => {
      vi.advanceTimersByTime(12000);
    });
    expect(screen.getByRole('button').textContent).toBe(before?.replace(/\d+s/, '12s'));
    expect(screen.queryByText(/sacred scriptures|compassionate guidance|synthesizing/i)).not.toBeInTheDocument();
  });

  it('shows the real backend status text when given', () => {
    render(<StreamingStatusPill visible statusText="Searching sacred wisdom" />);
    expect(screen.getByText('Searching sacred wisdom')).toBeInTheDocument();
  });

  it('does not invent an engine name or chunk count in the inspector', () => {
    render(<StreamingStatusPill visible />);
    fireEvent.click(screen.getByRole('button'));
    expect(screen.queryByText(/GraphRAG/i)).not.toBeInTheDocument();
    expect(screen.queryByText(/retrieved chunks/i)).not.toBeInTheDocument();
  });
});
