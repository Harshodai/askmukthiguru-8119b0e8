export const SIGNUP_SOURCES = ['guide_ai_spiritual_companion', 'guide_serene_mind', 'guide_spirit_guides', 'guide_beautiful_state', 'guide_self_centric', 'guide_anxiety', 'guide_suffering', 'launch_page'];

export function validSignup(value: unknown): value is { email: string; source: string; consent: true } {
  if (!value || typeof value !== 'object') return false;
  const row = value as Record<string, unknown>;
  return row.consent === true && typeof row.email === 'string' && row.email.length <= 254
    && /^[^\s@]+@[^\s@]+\.[A-Za-z]{2,}$/.test(row.email.trim())
    && typeof row.source === 'string' && SIGNUP_SOURCES.includes(row.source);
}

export function unsubscribeLink(email: string, token: string): string {
  if (!/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(token)) throw new Error('Invalid private link');
  // Fragments are not sent to hosting servers, analytics request URLs or referrers.
  return `https://askmukthiguru.lovable.app/unsubscribe#${new URLSearchParams({ email, token })}`;
}

export function confirmationContent(link: string) {
  const text = `Welcome to AskMukthiGuru's launch list.\n\nYou requested occasional updates about new guides, practices and the launch. Start with spiritual reflection: https://askmukthiguru.lovable.app/guides/ai-spiritual-companion\n\nOr explore the 3-minute Serene Mind practice: https://askmukthiguru.lovable.app/guides/serene-mind-practice\n\nUnsubscribe and erase your email at any time: ${link}\n\nYour address is kept for up to 12 months. No account is required. AskMukthiGuru offers spiritual reflection, not medical or mental-health treatment.`;
  const safe = link.replaceAll('&', '&amp;').replaceAll('"', '&quot;');
  // Email-safe equivalents of global background, foreground, card, ojas ink and border tokens.
  const theme = { background: '#f8f6f2', foreground: '#40312a', card: '#fcfbf8', ink: '#835c07', border: '#e0dbd1', muted: '#706054' };
  const site = 'https://askmukthiguru.lovable.app';
  return {
    subject: 'Welcome to AskMukthiGuru — begin with a moment for yourself',
    textContent: text,
    htmlContent: `<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Welcome to AskMukthiGuru</title></head>
<body style="margin:0;padding:0;background:${theme.background};color:${theme.foreground}">
<div style="display:none;max-height:0;overflow:hidden">Your signup is confirmed. Explore spiritual guidance, a gentle practice, and your private unsubscribe link.</div>
<table role="presentation" width="100%" cellspacing="0" cellpadding="0"><tr><td align="center" style="padding:24px 12px">
<table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="max-width:580px;background:${theme.card};border:1px solid ${theme.border};border-radius:8px">
<tr><td style="padding:32px 24px 24px;text-align:center;border-bottom:1px solid ${theme.border}">
<img src="${site}/images/askmukthiguru-3d-logo.webp" width="72" height="72" alt="" style="display:block;margin:0 auto 16px;border:0">
<p style="margin:0;color:${theme.ink};font:600 14px Arial,sans-serif">AskMukthiGuru</p>
<h1 style="margin:16px 0 12px;font:normal 30px/1.25 Georgia,serif">A little space for your inner life.</h1>
<p style="margin:0;color:${theme.muted};font:16px/1.7 Arial,sans-serif">You're on the launch list. Thank you for making room for reflection.</p></td></tr>
<tr><td style="padding:28px 24px;font:16px/1.7 Arial,sans-serif">
<p style="margin:0 0 24px">We'll email you occasionally about new guides, practices, and the AskMukthiGuru launch. You don't need to wait to begin.</p>
<p style="margin:0 0 8px;color:${theme.ink};font:600 12px Arial,sans-serif">01 · EXPLORE</p>
<h2 style="margin:0 0 8px;font:normal 23px/1.3 Georgia,serif">Spiritual guidance, with sources</h2>
<p style="margin:0 0 20px;color:${theme.muted}">Start with our guide to spiritual reflection, recorded teaching excerpts, and honest limits.</p>
<table role="presentation" cellspacing="0" cellpadding="0"><tr><td bgcolor="${theme.ink}" style="border-radius:6px"><a href="${site}/guides/ai-spiritual-companion" style="display:inline-block;padding:14px 20px;color:${theme.card};font:600 15px/1.5 Arial,sans-serif;text-decoration:none">Read the spiritual guidance guide →</a></td></tr></table>
<div style="margin-top:28px;padding-top:24px;border-top:1px solid ${theme.border}">
<p style="margin:0 0 8px;color:${theme.ink};font:600 12px Arial,sans-serif">02 · PAUSE</p>
<h2 style="margin:0 0 8px;font:normal 23px/1.3 Georgia,serif">Three minutes. Your own pace.</h2>
<p style="margin:0 0 12px;color:${theme.muted}">Explore the Serene Mind practice. Choose a comfortable breath; there's no feeling you need to force.</p>
<a href="${site}/guides/serene-mind-practice" style="color:${theme.ink};font-weight:600">Explore the 3-minute practice →</a></div></td></tr>
<tr><td style="padding:24px;border-top:1px solid ${theme.border};color:${theme.muted};font:13px/1.7 Arial,sans-serif">
<p style="margin:0 0 12px">You requested these launch updates. No account required. Your address is kept for up to 12 months.</p>
<p style="margin:0 0 12px"><a href="${safe}" style="color:${theme.ink}">Unsubscribe and erase my email</a> · <a href="${site}/privacy" style="color:${theme.ink}">Privacy</a></p>
<p style="margin:0">Spiritual reflection and personal practice—not medical or mental-health treatment, or a replacement for professional care.</p></td></tr>
</table></td></tr></table></body></html>`,
  };
}