import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import { ComprehensionFeedback } from '@/components/chat/ComprehensionFeedback';
import { memoryApi } from '@/lib/memoryApi';

vi.mock('@/lib/memoryApi', () => ({ memoryApi: { recordComprehension: vi.fn() } }));
vi.mock('react-i18next', () => ({ useTranslation: () => ({ t: (_: string, fallback: string) => fallback }) }));

describe('comprehension feedback', () => {
  it('reports failure and permits a successful retry for the same governed passage', async () => {
    vi.mocked(memoryApi.recordComprehension).mockRejectedValueOnce(new Error()).mockResolvedValueOnce(undefined);
    render(<ComprehensionFeedback evidenceId="passage-1" />);
    const button = screen.getByRole('button', { name: 'I need another example' });
    fireEvent.click(button);
    await screen.findByText('Feedback could not be saved. Try again.');
    fireEvent.click(button);
    await waitFor(() => expect(button.getAttribute('aria-pressed')).toBe('true'));
    expect(memoryApi.recordComprehension).toHaveBeenLastCalledWith('passage-1', 'needs_example');
  });
});
