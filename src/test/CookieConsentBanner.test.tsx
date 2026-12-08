import { describe, it, expect, beforeEach } from 'vitest';
import { act, render, screen, fireEvent } from '@testing-library/react';
import { DISCLAIMER_ACCEPTED_EVENT } from '@/components/common/SafetyDisclaimer';
import { CookieConsentBanner, getConsent } from '@/components/common/CookieConsentBanner';
import { MemoryRouter } from 'react-router-dom';

beforeEach(() => {
  localStorage.clear();
});

describe('CookieConsentBanner', () => {
  it('shows banner when no consent stored, then hides on accept', async () => {
    localStorage.setItem('askmukthiguru_disclaimer_accepted', 'true');
    render(
      <MemoryRouter>
        <CookieConsentBanner />
      </MemoryRouter>,
    );
    const accept = await screen.findByText('Accept all', {}, { timeout: 4000 });
    fireEvent.click(accept);
    expect(getConsent()).toBe('accepted');
  });

  it('does not show when consent already stored', () => {
    localStorage.setItem('askmukthiguru_consent_v1', 'rejected');
    render(
      <MemoryRouter>
        <CookieConsentBanner />
      </MemoryRouter>,
    );
    expect(screen.queryByText('Accept all')).toBeNull();
  });

  it('waits for the safety notice instead of stacking on it', async () => {
    render(
      <MemoryRouter>
        <CookieConsentBanner />
      </MemoryRouter>,
    );
    await act(async () => { await new Promise((r) => setTimeout(r, 1000)); });
    expect(screen.queryByText('Accept all')).toBeNull();
    act(() => {
      localStorage.setItem('askmukthiguru_disclaimer_accepted', 'true');
      window.dispatchEvent(new Event(DISCLAIMER_ACCEPTED_EVENT));
    });
    expect(await screen.findByText('Accept all', {}, { timeout: 4000 })).toBeInTheDocument();
  });

  it('uses the compact one-row mobile layout with 44px tap targets', async () => {
    localStorage.setItem('askmukthiguru_disclaimer_accepted', 'true');
    render(
      <MemoryRouter>
        <CookieConsentBanner />
      </MemoryRouter>,
    );
    const dialog = await screen.findByRole('dialog', {}, { timeout: 4000 });
    expect(dialog.className).toContain('max-h-[96px]');
    expect(dialog.className).toContain('sm:max-h-none');
    expect(dialog.className).toContain('bottom-[calc(0.5rem+env(safe-area-inset-bottom))]');
    const mobileSettings = screen.getByRole('button', { name: 'Settings' });
    expect(mobileSettings.className).toContain('sm:hidden');
    for (const name of ['Reject all', 'Accept all', 'Settings']) {
      expect(screen.getByRole('button', { name }).className).toContain('min-h-[44px]');
    }
  });

  it('keeps settings available on admin routes', async () => {
    localStorage.setItem('askmukthiguru_disclaimer_accepted', 'true');
    render(
      <MemoryRouter initialEntries={['/admin/ingestion']}>
        <CookieConsentBanner />
      </MemoryRouter>,
    );
    await act(async () => { await new Promise((r) => setTimeout(r, 1000)); });
    expect(screen.getByRole('button', { name: 'Cookie settings' })).toBeInTheDocument();
  });
});
