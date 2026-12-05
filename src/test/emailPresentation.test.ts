import { describe, expect, it } from 'vitest';
import {
  SIGNUP_SOURCES,
  confirmationContent,
  unsubscribeLink,
  validSignup,
} from '../../supabase/functions/launch-signup/email';

describe('launch email presentation and honest boundaries', () => {
  const link = unsubscribeLink('seeker+test@example.com', '11111111-1111-1111-1111-111111111111');

  it('preserves SIGNUP_SOURCES, validSignup, and fragment unsubscribeLink invariants', () => {
    expect(SIGNUP_SOURCES).toContain('launch_page');
    expect(validSignup({ email: 'seeker@example.com', source: 'launch_page', consent: true })).toBe(true);
    expect(link).toBe(
      'https://askmukthiguru.lovable.app/unsubscribe#email=seeker%2Btest%40example.com&token=11111111-1111-1111-1111-111111111111',
    );
  });

  it('builds a phone-friendly single-column HTML email with icon-192.png and preheader padding', () => {
    const { subject, htmlContent, textContent } = confirmationContent(link);

    expect(subject).toContain('AskMukthiGuru');
    expect(htmlContent).toContain('https://askmukthiguru.lovable.app/icon-192.png');
    expect(htmlContent).toContain('width="64" height="64" alt="AskMukthiGuru"');
    expect(htmlContent).not.toContain('askmukthiguru-3d-logo.webp');
    expect(htmlContent).toContain('max-width:560px');
    expect(htmlContent).toContain('#835c07');
    expect(htmlContent).toContain('#fcfbf8');
    expect(htmlContent).toContain('#f8f6f2');
    expect(htmlContent).toContain('Georgia');
    expect(htmlContent).toContain('16px/1.65');
    expect(htmlContent).toContain('&zwnj;&nbsp;');
    expect(textContent).toContain('AskMukthiGuru');
  });

  it('keeps exactly one clear guide CTA without a competing second guide CTA', () => {
    const { htmlContent, textContent } = confirmationContent(link);

    const guideUrl = 'https://askmukthiguru.lovable.app/guides/ai-spiritual-companion';
    expect(htmlContent).toContain(guideUrl);
    expect(htmlContent).toContain('Read the spiritual guidance guide');
    expect(textContent).toContain(`Read the spiritual guidance guide -> ${guideUrl}`);
    expect(htmlContent).not.toContain('/guides/serene-mind-practice');
    expect(textContent).not.toContain('/guides/serene-mind-practice');
  });

  it('includes source-linked teacher attribution, honest limits, retention, and private erase link', () => {
    const { htmlContent, textContent } = confirmationContent(link);
    const trustUrl = 'https://askmukthiguru.lovable.app/trust';
    const privacyUrl = 'https://askmukthiguru.lovable.app/privacy';

    for (const body of [htmlContent, textContent]) {
      expect(body).toContain('Sri Preethaji');
      expect(body).toContain('Sri Krishnaji');
      expect(body).toContain(trustUrl);
      expect(body).toContain(privacyUrl);
      expect(body).toMatch(/does not invent teacher quotes/i);
      expect(body).toMatch(/affiliation.*endorsement|endorsement/i);
      expect(body).toMatch(/not medical, clinical, or mental-health treatment/i);
      expect(body).toContain('12 months');
      expect(body).toContain('Unsubscribe and erase my email');
    }

    expect(htmlContent).toContain(link.replaceAll('&', '&amp;'));
    expect(textContent).toContain(link);
  });

  it('escapes special HTML characters in the unsubscribe link and leaks no hardcoded recipient', () => {
    const injected = 'https://askmukthiguru.lovable.app/unsubscribe#email=a%2Bb&token=1&x="><script>';
    const { htmlContent } = confirmationContent(injected);

    expect(htmlContent).not.toContain('"><script>');
    expect(htmlContent).toContain('&quot;&gt;&lt;script&gt;');
    expect(htmlContent).not.toContain('kharshaengineer@gmail.com');
  });
});
