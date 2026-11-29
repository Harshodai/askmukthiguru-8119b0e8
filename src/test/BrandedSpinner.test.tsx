import { render, screen } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import { BrandedSpinner, GoldenOrbLoader, InlineSpinner } from '@/components/common/BrandedSpinner';
import { Spinner } from '@/components/ui/spinner';

describe('golden orb loaders', () => {
  it('uses the real orb asset for the full-screen branded loader', () => {
    render(<BrandedSpinner />);

    expect(screen.getByRole('status', { name: 'Loading AskMukthiGuru' })).toBeInTheDocument();
    expect(screen.getByAltText('')).toHaveAttribute('src', '/images/ekam-golden-orb-lotus-square.png');
    expect(screen.getByText('AskMukthiGuru')).toBeInTheDocument();
  });

  it('keeps inline loading text and status semantics', () => {
    render(<InlineSpinner />);

    expect(screen.getByRole('status', { name: 'Loading' })).toBeInTheDocument();
    expect(screen.getByText('Loading')).toBeInTheDocument();
  });

  it('keeps the shared spinner usable as a compact React node', () => {
    render(<Spinner />);

    expect(screen.getByRole('status', { name: 'Loading' })).toBeInTheDocument();
  });

  it('supports a custom accessible label for focused loading states', () => {
    render(<GoldenOrbLoader label="Loading your practice" />);

    expect(screen.getByRole('status', { name: 'Loading your practice' })).toBeInTheDocument();
  });
});
