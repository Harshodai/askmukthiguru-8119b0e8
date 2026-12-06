import { afterAll, afterEach, describe, expect, it } from 'vitest';
import { render, screen } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { changeUiLanguage } from '@/i18n';
import PrivacyPage from '@/pages/PrivacyPage';
import { LOCALES } from '../../scripts/i18n/lib.mjs';
import en from '@/locales/en.json';

describe('PrivacyPage localized rendering (PV9)', () => {
  const originalGpcDescriptor = Object.getOwnPropertyDescriptor(Navigator.prototype, 'globalPrivacyControl')
    ?? Object.getOwnPropertyDescriptor(navigator, 'globalPrivacyControl');

  afterEach(() => {
    if (originalGpcDescriptor) {
      Object.defineProperty(navigator, 'globalPrivacyControl', originalGpcDescriptor);
    } else {
      delete (navigator as unknown as { globalPrivacyControl?: unknown }).globalPrivacyControl;
    }
  });

  afterAll(async () => {
    await changeUiLanguage('en');
  });

  for (const locale of LOCALES) {
    it(`renders localized privacy notice, cookie/GPC controls, and AI boundaries for ${locale}`, async () => {
      await changeUiLanguage(locale);
      const firstRender = render(
        <MemoryRouter>
          <PrivacyPage />
        </MemoryRouter>,
      );

      const heading = screen.getByRole('heading', { level: 1 });
      expect(heading.textContent?.trim()).not.toBe('');
      expect(heading.textContent).not.toContain('privacy.title');

      const cookieStatus = screen.getByTestId('privacy-cookie-status');
      const unsetText = cookieStatus.textContent?.trim() ?? '';
      expect(unsetText).not.toBe('');
      expect(unsetText).not.toContain('privacy.cookiesStatus');

      const mailto = screen.getByRole('link', { name: /@/ });
      expect(mailto.getAttribute('href')).toMatch(/^mailto:/);

      const unsubscribeLink = document.querySelector('a[href="/unsubscribe"]');
      expect(unsubscribeLink).not.toBeNull();
      expect(unsubscribeLink?.textContent?.trim()).not.toBe('');

      const bodyText = document.body.textContent ?? '';
      expect(bodyText).not.toContain('privacy.');
      // Non-English locales must not leak raw English headings or core policy copy.
      if (locale !== 'en') {
        expect(heading.textContent).not.toBe(en.privacy.title);
        expect(bodyText).not.toContain(en.privacy.cookiesNecessary);
        expect(bodyText).not.toContain(en.privacy.cookiesOptional);
        expect(bodyText).not.toContain(en.privacy.neverTrain);
        expect(bodyText).not.toContain(en.privacy.aiBoundariesNote);
        expect(bodyText).not.toContain(en.privacy.serviceAvailabilityNote);
      }

      firstRender.unmount();

      // Verify Global Privacy Control (GPC) active status renders cleanly in every locale.
      Object.defineProperty(navigator, 'globalPrivacyControl', {
        configurable: true,
        get: () => true,
      });
      render(
        <MemoryRouter>
          <PrivacyPage />
        </MemoryRouter>,
      );
      const gpcStatus = screen.getByTestId('privacy-cookie-status').textContent?.trim() ?? '';
      expect(gpcStatus).not.toBe('');
      expect(gpcStatus).not.toContain('privacy.cookiesStatus');
      expect(gpcStatus).not.toBe(unsetText);
      if (locale !== 'en') {
        expect(gpcStatus).not.toBe(en.privacy.cookiesStatusGpc);
      }
    });
  }
});
