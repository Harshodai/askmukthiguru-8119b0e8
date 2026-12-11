import { describe, expect, it, vi } from 'vitest';
import { render, screen, fireEvent } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { JourneyOverview } from '@/components/profile/JourneyOverview';
import type { MeditationStats } from '@/lib/meditationStorage';
import type { Conversation } from '@/lib/chatStorage';

const stats: MeditationStats = {
  totalSessions: 12,
  totalMinutes: 180,
  totalCycles: 40,
  streakDays: 5,
  longestStreakDays: 9,
  lastSessionDate: new Date(),
};

const zeroStats: MeditationStats = {
  totalSessions: 0,
  totalMinutes: 0,
  totalCycles: 0,
  streakDays: 0,
  longestStreakDays: 0,
  lastSessionDate: null,
};

const conversations = [
  { id: 'c1', preview: 'What is the beautiful state?', updatedAt: new Date() },
  { id: 'c2', preview: 'How to calm anxiety?', updatedAt: new Date() },
] as unknown as Conversation[];

const baseProps = {
  displayName: 'Maya',
  email: 'maya@example.com',
  familiarityLevel: 'Seeker',
  languageLabel: 'English',
  toneLabel: 'Gentle',
  avatarDataUrl: null,
  avatarUrl: null,
  stats,
  conversations,
  personalInsights: [{ kind: 'rhythm', text: 'Steady practice this week.' }],
  metrics: null,
  dailyWisdom: null,
  onNavigate: vi.fn(),
  onContinueChat: vi.fn(),
  onPractice: vi.fn(),
  onKnowledgeGraph: vi.fn(),
} as unknown as Parameters<typeof JourneyOverview>[0];

describe('JourneyOverview (Profile UX overhaul)', () => {
  it('renders Journey metrics without secondary hero duplication', () => {
    render(<JourneyOverview {...baseProps} />, { wrapper: MemoryRouter });

    // Metric tiles carry real values from ProfileStatTiles.
    expect(screen.getByText('12')).toBeInTheDocument();
    expect(screen.getByText('180')).toBeInTheDocument();

    // Secondary hero is removed (unified in ProfilePage) — no duplicate journey-name heading.
    const duplicateHero = document.querySelector('section[aria-labelledby="journey-name"]');
    expect(duplicateHero).toBeNull();


  });

  it('shows exactly one next-step action: continue when practiced, choose when fresh', () => {
    const { rerender } = render(<JourneyOverview {...baseProps} />, { wrapper: MemoryRouter });
    expect(screen.getByText('Continue your practice')).toBeInTheDocument();
    expect(screen.queryByText('Choose a practice')).toBeNull();

    rerender(<JourneyOverview {...baseProps} stats={zeroStats} />);
    expect(screen.getByText('Choose a practice')).toBeInTheDocument();
    expect(screen.queryByText('Continue your practice')).toBeNull();
  });

  it('merges conversations and reflections into one recent-activity list', () => {
    render(<JourneyOverview {...baseProps} />, { wrapper: MemoryRouter });
    expect(screen.getByText('Recent activity')).toBeInTheDocument();
    expect(screen.getByText('What is the beautiful state?')).toBeInTheDocument();
    expect(screen.getByText('Steady practice this week.')).toBeInTheDocument();
    // Old split cards are gone.
    expect(screen.queryByText('Recent conversations')).toBeNull();
    expect(screen.queryByText('Recent reflections')).toBeNull();
    expect(screen.queryByText('Your spaces')).toBeNull();
    expect(screen.queryByText('How your guidance is personalized')).toBeNull();
  });

  it('routes empty and populated conversation states without dead ends', () => {
    const { rerender } = render(<JourneyOverview {...baseProps} />, { wrapper: MemoryRouter });
    fireEvent.click(screen.getByText('What is the beautiful state?'));
    expect(baseProps.onContinueChat).toHaveBeenCalledWith('c1');

    rerender(<JourneyOverview {...baseProps} conversations={[]} personalInsights={[]} />);
    expect(screen.getByText('Start your first conversation')).toBeInTheDocument();
  });

  it('explains personalization through a single link to the profile tab', () => {
    const onNavigate = vi.fn();
    render(<JourneyOverview {...baseProps} conversations={[]} personalInsights={[]} onNavigate={onNavigate} />, { wrapper: MemoryRouter });
    fireEvent.click(screen.getByText('How personalization works'));
    expect(onNavigate).toHaveBeenCalledTimes(1);
    expect(onNavigate).toHaveBeenCalledWith('profile');
  });

  it('resumes the latest conversation directly and opens memory controls separately', () => {
    const onContinueChat = vi.fn();
    const onManageMemory = vi.fn();
    const { rerender } = render(
      <JourneyOverview {...baseProps} onContinueChat={onContinueChat} onManageMemory={onManageMemory} />,
      { wrapper: MemoryRouter },
    );

    fireEvent.click(screen.getByRole('button', { name: 'Continue last conversation' }));
    expect(onContinueChat).toHaveBeenCalledWith('c1');
    expect(onManageMemory).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole('button', { name: 'Manage memory consent' }));
    expect(onManageMemory).toHaveBeenCalledTimes(1);

    rerender(<JourneyOverview {...baseProps} conversations={[]} onManageMemory={onManageMemory} />);
    expect(screen.queryByRole('button', { name: 'Continue last conversation' })).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Manage memory consent' })).toBeInTheDocument();
  });
});
