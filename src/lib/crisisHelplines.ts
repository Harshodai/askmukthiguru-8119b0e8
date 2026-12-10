/**
 * Crisis helplines shown in frontend copy (first-run safety notice, landing
 * crisis dialog).
 *
 * config/helplines.yaml is the single source of truth for every number; this
 * is a deliberately small mirror of it, because the browser bundle cannot read
 * the YAML at runtime. src/test/crisisHelplines.test.ts fails if any entry
 * here drifts from the registry, so a number is never changed in one place
 * only. Order matters: the line the owner has call-verified (Tele-MANAS) and
 * the national emergency number come first; both answer 24/7 at no cost.
 */
export interface CrisisLine {
  /** Exact `name` of the matching entry in config/helplines.yaml. */
  registryName: string;
  /** Short label shown to the seeker. */
  label: string;
  /** Number as displayed. Must appear in the registry entry's `contact`. */
  display: string;
  /** Digits (and leading +) for the tel: link. */
  tel: string;
  /** Exact `hours` of the registry entry. */
  hours: string;
  /** Registry `region`; error cards only show India lines. */
  region?: string;
  /** 'sms' lines are text-only shortcodes and never rendered as tel: links. */
  kind?: 'call' | 'sms';
}

export const INDIA_CRISIS_LINES: readonly CrisisLine[] = [
  {
    registryName: 'Tele-MANAS (National Mental Health Helpline)',
    label: 'Tele-MANAS',
    display: '14416',
    tel: '14416',
    hours: '24/7, free',
    region: 'India',
    kind: 'call',
  },
  {
    registryName: 'National Emergency Services',
    label: 'Emergency',
    display: '112',
    tel: '112',
    hours: '24/7',
    region: 'India',
    kind: 'call',
  },
  {
    registryName: 'Vandrevala Foundation',
    label: 'Vandrevala Foundation',
    display: '+91 9999 666 555',
    tel: '+919999666555',
    hours: '24/7',
    region: 'India',
    kind: 'call',
  },
];

export const US_CRISIS_LINES: readonly CrisisLine[] = [
  {
    registryName: '988 Suicide & Crisis Lifeline',
    label: '988 Suicide & Crisis Lifeline',
    display: '988',
    tel: '988',
    hours: '24/7',
    region: 'United States',
    kind: 'call',
  },
];

const OTHER_CALL_VERIFIED_LINES: readonly CrisisLine[] = [
  {
    registryName: 'iCall',
    label: 'iCall',
    display: '9152987821',
    tel: '9152987821',
    hours: 'Mon-Sat, 8am-9pm IST',
    region: 'India',
    kind: 'call',
  },
  {
    registryName: 'AASRA',
    label: 'AASRA',
    display: '022 2754 6669',
    tel: '02227546669',
    hours: '24/7',
    region: 'India',
    kind: 'call',
  },
  {
    registryName: 'Sneha',
    label: 'Sneha',
    display: '044-24640050',
    tel: '04424640050',
    hours: 'Hours differ by source; call to confirm',
    region: 'India',
    kind: 'call',
  },
  {
    registryName: 'Crisis Text Line',
    label: 'Crisis Text Line',
    display: 'Text HOME to 741741',
    tel: '',
    hours: '24/7',
    region: 'United States',
    kind: 'sms',
  },
  {
    registryName: 'Samaritans',
    label: 'Samaritans',
    display: '116 123',
    tel: '116123',
    hours: '24/7, free',
    region: 'United Kingdom',
    kind: 'call',
  },
  {
    registryName: 'SHOUT',
    label: 'SHOUT',
    display: 'Text SHOUT to 85258',
    tel: '',
    hours: '24/7',
    region: 'United Kingdom',
    kind: 'sms',
  },
];

/**
 * T1-17: every line whose `last_verified_by_call` is non-null in
 * config/helplines.yaml (owner call-verified all ten on 2026-11-15).
 * src/test/crisisHelplines.test.tsx fails if this list drifts from the registry.
 */
export const CALL_VERIFIED_CRISIS_LINES: readonly CrisisLine[] = [
  ...INDIA_CRISIS_LINES,
  ...US_CRISIS_LINES,
  ...OTHER_CALL_VERIFIED_LINES,
];

/**
 * Shown on chat error cards, which render even when the backend is down and say
 * "help is available now". So: India phone lines that answer 24/7 only. US/UK
 * numbers do not help a seeker in India, SMS shortcodes cannot be tel: links, and
 * office-hours lines (iCall, Sneha) would contradict "now". Tele-MANAS stays first.
 */
const ERROR_CARD_ORDER = ['Tele-MANAS', 'Emergency', 'AASRA', 'Vandrevala Foundation'];
export const ERROR_CARD_CRISIS_LINES: readonly CrisisLine[] = CALL_VERIFIED_CRISIS_LINES.filter(
  (l) => l.region === 'India' && l.kind === 'call' && l.hours.startsWith('24/7'),
).sort((a, b) => ERROR_CARD_ORDER.indexOf(a.label) - ERROR_CARD_ORDER.indexOf(b.label));
