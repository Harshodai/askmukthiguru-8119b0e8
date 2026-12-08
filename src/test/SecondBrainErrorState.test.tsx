import { readFileSync } from 'node:fs';
import { dirname, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { describe, expect, it } from 'vitest';

const source = readFileSync(
  resolve(dirname(fileURLToPath(import.meta.url)), '../pages/SecondBrainPage.tsx'),
  'utf8',
);
const en = JSON.parse(
  readFileSync(resolve(dirname(fileURLToPath(import.meta.url)), '../locales/en.json'), 'utf8'),
) as { brain: Record<string, unknown> };

describe('Second Brain unavailable state', () => {
  it('explains the separate Profile Memory store and offers a fallback link', () => {
    expect(source).toContain("t('brain.vaultSeparateNote'");
    expect(en.brain.vaultSeparateNote).toEqual(expect.stringContaining('separate from Profile Memory.'));
    expect(source).toContain("{t('profile.tabs.memory')}");
    expect(source).toContain('to="/profile?tab=memory"');
  });

  it('surfaces a wrong passphrase and drops the derived key instead of keeping it', () => {
    expect(source).toContain("t('brain.unlockWrong'");
    expect(source).toMatch(/if \(unlock\) \{[\s\S]*setBrainUnlockKey\(undefined\)/);
    expect(en.brain.unlockWrong).toEqual(expect.any(String));
  });

  it('translates the vault kind labels instead of printing raw enum values', () => {
    expect(source).toContain('t(`brain.kinds.${k}`, k)');
    expect(source).toContain('t(`brain.kinds.${item.kind}`, item.kind)');
    expect(en.brain.kinds).toEqual(expect.objectContaining({ reflection: 'Reflection' }));
  });
});
