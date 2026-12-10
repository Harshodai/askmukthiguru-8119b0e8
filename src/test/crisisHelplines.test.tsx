import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { parse } from 'yaml';
import { render, screen } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import { CrisisLines } from '@/components/common/CrisisLines';
import { CALL_VERIFIED_CRISIS_LINES, ERROR_CARD_CRISIS_LINES, INDIA_CRISIS_LINES, US_CRISIS_LINES } from '@/lib/crisisHelplines';

interface RegistryEntry {
  name: string;
  contact: string;
  hours?: string | null;
  last_verified_by_call?: string | null;
}

const registry: RegistryEntry[] = parse(
  readFileSync(resolve(__dirname, '../../config/helplines.yaml'), 'utf8'),
).crisis_helplines;

describe('frontend crisis helplines mirror config/helplines.yaml', () => {
  it.each([...INDIA_CRISIS_LINES, ...US_CRISIS_LINES])('$label matches its registry entry', (line) => {
    const entry = registry.find((e) => e.name === line.registryName);
    expect(entry, `no registry entry named ${line.registryName}`).toBeDefined();
    expect(entry!.contact).toContain(line.display);
    expect(entry!.hours).toBe(line.hours);
    expect(line.tel.replace(/^\+/, '')).toBe(line.display.replace(/\D/g, ''));
  });

  it('leads with the call-verified line', () => {
    const first = registry.find((e) => e.name === INDIA_CRISIS_LINES[0].registryName);
    expect(first?.last_verified_by_call).toBeTruthy();
  });

  it('no locale carries its own copy of the safety-notice numbers', () => {
    const locales = ['en', 'hi', 'kn', 'ml', 'mr', 'ta', 'te'];
    for (const lng of locales) {
      const raw = readFileSync(resolve(__dirname, `../locales/${lng}.json`), 'utf8');
      // The safety notice reads its numbers from crisisHelplines.ts now; a
      // per-locale string is how bn ended up with a stale Vandrevala number.
      expect(JSON.parse(raw).common.crisisNumbers, lng).toBeUndefined();
      expect(raw, lng).not.toMatch(/1860-2662-345|১৮৬০/);
    }
  });

  it('renders every number as a tap-to-call link', () => {
    render(<CrisisLines lines={INDIA_CRISIS_LINES} />);
    for (const line of INDIA_CRISIS_LINES) {
      const link = screen.getByRole('link', { name: `Call ${line.label} at ${line.display}` });
      expect(link).toHaveAttribute('href', `tel:${line.tel}`);
    }
  });
});

// T1-17: the error-card constant must list exactly the registry entries that
// have a non-null last_verified_by_call.
describe('CALL_VERIFIED_CRISIS_LINES (T1-17)', () => {
  it('lists exactly the registry entries with last_verified_by_call', () => {
    const verified = registry.filter((e) => e.last_verified_by_call).map((e) => e.name).sort();
    const listed = CALL_VERIFIED_CRISIS_LINES.map((l) => l.registryName).sort();
    expect(listed).toEqual(verified);
    expect(listed.length).toBeGreaterThan(0);
  });

  it.each([...CALL_VERIFIED_CRISIS_LINES])('$label mirrors its registry entry', (line) => {
    const entry = registry.find((e) => e.name === line.registryName);
    expect(entry!.contact).toContain(line.display);
    expect(entry!.hours).toBe(line.hours);
  });
});

// Error cards say "help is available now" to a seeker in India while the backend may be down,
// so they show only India phone lines that answer 24/7 (no SMS shortcodes, no US/UK numbers,
// no office-hours lines), with Tele-MANAS first.
describe('ERROR_CARD_CRISIS_LINES', () => {
  it('is the India, 24/7, call-only subset of the call-verified lines', () => {
    expect(ERROR_CARD_CRISIS_LINES[0].registryName).toBe(INDIA_CRISIS_LINES[0].registryName);
    for (const line of ERROR_CARD_CRISIS_LINES) {
      expect(CALL_VERIFIED_CRISIS_LINES).toContain(line);
      expect(line.region).toBe('India');
      expect(line.kind).toBe('call');
      expect(line.hours.startsWith('24/7')).toBe(true);
      expect(line.tel.replace(/^\+/, '')).toBe(line.display.replace(/\D/g, ''));
    }
    expect(ERROR_CARD_CRISIS_LINES.map((l) => l.label)).toEqual([
      'Tele-MANAS',
      'Emergency',
      'AASRA',
      'Vandrevala Foundation',
    ]);
  });
});
