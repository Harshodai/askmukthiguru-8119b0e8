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
  const site = 'https://askmukthiguru.lovable.app';
  const guideUrl = `${site}/guides/ai-spiritual-companion`;
  const trustUrl = `${site}/trust`;
  const privacyUrl = `${site}/privacy`;
  const text = [
    'AskMukthiGuru — Launch list confirmation',
    '',
    'Thank you for joining the AskMukthiGuru launch list. We will send occasional updates when new guides, practices, and launch milestones are ready.',
    '',
    `Read the spiritual guidance guide -> ${guideUrl}`,
    '',
    'Sources and honest boundaries:',
    `- Recorded excerpts cite teachings of Sri Preethaji and Sri Krishnaji with source links (${trustUrl}).`,
    '- AskMukthiGuru does not invent teacher quotes and does not claim official affiliation with or endorsement by Sri Preethaji, Sri Krishnaji, or Ekam.',
    '- AskMukthiGuru offers spiritual reflection and personal practice — not medical, clinical, or mental-health treatment, and not a substitute for professional care.',
    '',
    'Your privacy:',
    '- No account is required. Your email address is used only for launch updates and kept for up to 12 months.',
    `- Unsubscribe and erase my email: ${link}`,
    `- Privacy policy: ${privacyUrl}`,
  ].join('\n');
  const safe = link
    .replaceAll('&', '&amp;')
    .replaceAll('"', '&quot;')
    .replaceAll('<', '&lt;')
    .replaceAll('>', '&gt;')
    .replaceAll("'", '&#39;');
  // Email-safe equivalents of global background, foreground, card, ojas ink and border tokens.
  const theme = {
    background: '#f8f6f2',
    foreground: '#40312a',
    card: '#fcfbf8',
    ink: '#835c07',
    border: '#e0dbd1',
    muted: '#706054',
  };
  const preheaderPadding = '&#847;&zwnj;&nbsp;'.repeat(45);

  return {
    subject: 'Welcome to AskMukthiGuru — your launch list confirmation',
    textContent: text,
    htmlContent: `<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>AskMukthiGuru — Launch List Confirmation</title></head>
<body style="margin:0;padding:0;background:${theme.background};color:${theme.foreground};font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Helvetica,Arial,sans-serif">
<div style="display:none;font-size:1px;line-height:1px;max-height:0;max-width:0;opacity:0;overflow:hidden;mso-hide:all">Your AskMukthiGuru launch update signup is confirmed. Explore the spiritual guidance guide or unsubscribe anytime.${preheaderPadding}</div>
<table role="presentation" width="100%" cellspacing="0" cellpadding="0" border="0" style="width:100%;background:${theme.background}">
<tr><td align="center" style="padding:24px 12px">
<table role="presentation" width="100%" cellspacing="0" cellpadding="0" border="0" style="width:100%;max-width:560px;background:${theme.card};border:1px solid ${theme.border};border-radius:10px">
<tr><td style="padding:32px 24px 24px;text-align:center;border-bottom:1px solid ${theme.border}">
<img src="${site}/icon-192.png" width="64" height="64" alt="AskMukthiGuru" style="display:block;width:64px;height:64px;margin:0 auto 14px;border:0;border-radius:14px">
<p style="margin:0;color:${theme.ink};font:600 13px/1.4 -apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Helvetica,Arial,sans-serif;letter-spacing:0.05em;text-transform:uppercase">AskMukthiGuru</p>
<h1 style="margin:14px 0 10px;color:${theme.foreground};font:normal 28px/1.25 Georgia,'Times New Roman',serif">A quiet space for spiritual reflection.</h1>
<p style="margin:0;color:${theme.muted};font:16px/1.65 -apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Helvetica,Arial,sans-serif">Your launch update signup is confirmed. Thank you for making time to explore.</p>
</td></tr>
<tr><td style="padding:28px 24px;color:${theme.foreground};font:16px/1.65 -apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Helvetica,Arial,sans-serif">
<p style="margin:0 0 18px">We will email you occasionally about new guides, practices, and AskMukthiGuru launch updates.</p>
<h2 style="margin:0 0 8px;color:${theme.foreground};font:normal 22px/1.3 Georgia,'Times New Roman',serif">Spiritual guidance, with clear sources</h2>
<p style="margin:0 0 22px;color:${theme.muted}">Begin with our guide on how AskMukthiGuru pairs recorded teaching excerpts with honest boundaries.</p>
<table role="presentation" cellspacing="0" cellpadding="0" border="0"><tr><td bgcolor="${theme.ink}" style="border-radius:8px"><a href="${guideUrl}" style="display:inline-block;padding:13px 22px;color:${theme.card};font:600 15px/1.4 -apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Helvetica,Arial,sans-serif;text-decoration:none">Read the spiritual guidance guide &rarr;</a></td></tr></table>
<div style="margin-top:24px;padding:16px;background:${theme.background};border:1px solid ${theme.border};border-radius:8px;font-size:14px;line-height:1.6;color:${theme.muted}">
<p style="margin:0 0 8px;color:${theme.foreground};font-weight:600">Attribution &amp; honest limits</p>
<p style="margin:0 0 8px">Recorded excerpts cite the teachings of Sri Preethaji and Sri Krishnaji with source links (<a href="${trustUrl}" style="color:${theme.ink};text-decoration:underline">Trust &amp; Transparency</a>). AskMukthiGuru does not invent teacher quotes and does not claim official affiliation with or endorsement by the teachers or Ekam.</p>
<p style="margin:0">AskMukthiGuru offers spiritual reflection and personal practice &mdash; not medical, clinical, or mental-health treatment, and not a substitute for professional care.</p>
</div>
</td></tr>
<tr><td style="padding:20px 24px 26px;border-top:1px solid ${theme.border};color:${theme.muted};font:13px/1.65 -apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Helvetica,Arial,sans-serif">
<p style="margin:0 0 10px">You requested these launch updates. No account is required, and your email address is kept for up to 12 months.</p>
<p style="margin:0"><a href="${safe}" style="color:${theme.ink};font-weight:600;text-decoration:underline">Unsubscribe and erase my email</a> &middot; <a href="${privacyUrl}" style="color:${theme.ink};text-decoration:underline">Privacy</a> &middot; <a href="${trustUrl}" style="color:${theme.ink};text-decoration:underline">Trust &amp; Transparency</a></p>
</td></tr>
</table>
</td></tr>
</table>
</body></html>`,
  };
}
