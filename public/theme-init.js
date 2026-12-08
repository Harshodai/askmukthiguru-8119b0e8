// Apply the saved theme before first paint so the page never flashes the wrong one,
// and seed Google Consent Mode v2 defaults before deferred analytics scripts run.
// Loaded as an external 'self' script to comply with strict CSP (no 'unsafe-inline').
(function () {
  try {
    var pref = (JSON.parse(localStorage.getItem('askmukthiguru_profile') || '{}') || {}).theme || 'system';
    var dark = pref === 'dark' || (pref === 'system' && window.matchMedia('(prefers-color-scheme: dark)').matches);
    document.documentElement.classList.toggle('dark', dark);
    document.documentElement.style.colorScheme = dark ? 'dark' : 'light';
  } catch (e) { /* storage unavailable: keep the default */ }

  var saved = null;
  try {
    saved = localStorage.getItem('askmukthiguru_consent_v1');
  } catch (e) { /* storage unavailable: keep denied */ }

  var gpc = typeof navigator !== 'undefined' && navigator.globalPrivacyControl === true;
  var analyticsStorage = saved === 'accepted' && !gpc ? 'granted' : 'denied';

  window.dataLayer = window.dataLayer || [];
  window.dataLayer.push([
    'consent',
    'default',
    {
      analytics_storage: analyticsStorage,
      ad_storage: 'denied',
      ad_user_data: 'denied',
      ad_personalization: 'denied',
      functionality_storage: 'granted',
      security_storage: 'granted',
    },
  ]);

  window.__askmukthiguruConsent = {
    choice: saved === 'accepted' || saved === 'rejected' ? saved : null,
    analytics_storage: analyticsStorage,
    globalPrivacyControl: gpc,
  };
})();
