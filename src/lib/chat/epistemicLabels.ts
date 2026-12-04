export const EPISTEMIC_CATEGORIES = [
  'verbatim_evidence',
  'verified_correction',
  'paraphrase',
  'interpretation',
  'synthesis',
  'application',
  'editorial_narration',
] as const;

export type EpistemicCategoryValue = (typeof EPISTEMIC_CATEGORIES)[number];

export interface EpistemicLabelMeta {
  category: EpistemicCategoryValue;
  label: string;
  shortLabel: string;
  description: string;
  isVerbatim: boolean;
}

export interface ComprehensionRecoveryMeta {
  active: boolean;
  strategy_used?: string | null;
  concept?: string | null;
  excluded_prior_evidence_ids?: string[];
  feedback_prompt?: string | null;
}

const EPISTEMIC_LABELS: Record<EpistemicCategoryValue, Omit<EpistemicLabelMeta, 'category'>> = {
  verbatim_evidence: {
    label: 'Verbatim teacher words',
    shortLabel: 'Verbatim',
    description: "Direct recorded words from the teacher's discourse.",
    isVerbatim: true,
  },
  verified_correction: {
    label: 'Verified transcript correction',
    shortLabel: 'Verified correction',
    description: 'Human-verified transcript correction anchored to the original recording.',
    isVerbatim: true,
  },
  paraphrase: {
    label: 'Source-grounded paraphrase',
    shortLabel: 'Paraphrase',
    description: 'Restatement grounded in cited teaching sources, not a verbatim quote.',
    isVerbatim: false,
  },
  interpretation: {
    label: 'Interpretive guidance',
    shortLabel: 'Interpretation',
    description: 'Reflective guidance based on general spiritual context, not a direct teacher quote.',
    isVerbatim: false,
  },
  synthesis: {
    label: 'Multi-source synthesis',
    shortLabel: 'Synthesis',
    description: 'Synthesized across multiple cited teaching passages, not a single verbatim quote.',
    isVerbatim: false,
  },
  application: {
    label: 'Applied reflection',
    shortLabel: 'Application',
    description: "Illustrative application or practice framing, not the teacher's own words.",
    isVerbatim: false,
  },
  editorial_narration: {
    label: 'Editorial narration',
    shortLabel: 'Editorial',
    description: 'Editorial context framing surrounding the cited teachings.',
    isVerbatim: false,
  },
};

const RECOVERY_STRATEGY_LABELS: Record<string, string> = {
  teacher_parable: 'Teacher story & parable',
  simpler_language: 'Simpler framing',
  step_by_step: 'Step-by-step explanation',
  contrastive: 'Contrastive perspective',
};

export function normalizeEpistemicCategory(value: unknown): EpistemicCategoryValue | null {
  if (typeof value !== 'string') return null;
  const normalized = value.trim().toLowerCase();
  if ((EPISTEMIC_CATEGORIES as readonly string[]).includes(normalized)) {
    return normalized as EpistemicCategoryValue;
  }
  return null;
}

export function getEpistemicLabelMeta(
  category: string | null | undefined,
): EpistemicLabelMeta | null {
  const normalized = normalizeEpistemicCategory(category);
  if (!normalized) return null;
  return {
    category: normalized,
    ...EPISTEMIC_LABELS[normalized],
  };
}

export function resolveMessageEpistemicCategory(message: unknown): EpistemicCategoryValue | null {
  if (!message || typeof message !== 'object') return null;
  const record = message as Record<string, unknown>;
  const direct =
    normalizeEpistemicCategory(record.epistemicCategory) ??
    normalizeEpistemicCategory(record.epistemic_category);
  if (direct) return direct;
  const verification = record.verification;
  if (verification && typeof verification === 'object') {
    const verRecord = verification as Record<string, unknown>;
    return (
      normalizeEpistemicCategory(verRecord.epistemic_category) ??
      normalizeEpistemicCategory(verRecord.epistemicCategory)
    );
  }
  return null;
}

export function resolveComprehensionRecovery(message: unknown): ComprehensionRecoveryMeta | null {
  if (!message || typeof message !== 'object') return null;
  const record = message as Record<string, unknown>;
  const raw =
    record.comprehensionRecovery ??
    record.comprehension_recovery ??
    (record.verification && typeof record.verification === 'object'
      ? (record.verification as Record<string, unknown>).comprehension_recovery
      : undefined);
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return null;
  const rec = raw as Record<string, unknown>;
  if (rec.active !== true) return null;
  const excluded = Array.isArray(rec.excluded_prior_evidence_ids)
    ? rec.excluded_prior_evidence_ids.filter((item): item is string => typeof item === 'string' && item.trim().length > 0)
    : undefined;
  return {
    active: true,
    strategy_used: typeof rec.strategy_used === 'string' ? rec.strategy_used : null,
    concept: typeof rec.concept === 'string' ? rec.concept : null,
    excluded_prior_evidence_ids: excluded,
    feedback_prompt: typeof rec.feedback_prompt === 'string' ? rec.feedback_prompt : null,
  };
}

export function formatRecoveryStrategyLabel(strategy: string | null | undefined): string | null {
  if (typeof strategy !== 'string') return null;
  const trimmed = strategy.trim().toLowerCase();
  if (!trimmed) return null;
  if (trimmed in RECOVERY_STRATEGY_LABELS) {
    return RECOVERY_STRATEGY_LABELS[trimmed];
  }
  return trimmed.replace(/_/g, ' ');
}
