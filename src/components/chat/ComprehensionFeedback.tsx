import { useState } from 'react';
import { useTranslation } from 'react-i18next';
import { memoryApi } from '@/lib/memoryApi';

type Signal = 'understood' | 'needs_example';

export function ComprehensionFeedback({ evidenceId }: { evidenceId: string }) {
  const { t } = useTranslation();
  const [saved, setSaved] = useState<Signal | null>(null);
  const [pending, setPending] = useState(false);
  const [error, setError] = useState(false);

  async function submit(signal: Signal) {
    setPending(true);
    setError(false);
    try {
      await memoryApi.recordComprehension(evidenceId, signal);
      setSaved(signal);
    } catch {
      setError(true);
    } finally {
      setPending(false);
    }
  }

  return (
    <fieldset disabled={pending} className="my-3 flex flex-wrap gap-2 text-sm">
      <legend>{t('chat.comprehensionPrompt', 'Was the first passage clear?')}</legend>
      <button type="button" aria-pressed={saved === 'understood'} onClick={() => void submit('understood')}>
        {t('chat.comprehensionUnderstood', 'I understood it')}
      </button>
      <button type="button" aria-pressed={saved === 'needs_example'} onClick={() => void submit('needs_example')}>
        {t('chat.comprehensionExample', 'I need another example')}
      </button>
      <span role="status">{error ? t('chat.comprehensionError', 'Feedback could not be saved. Try again.')
        : saved ? t('chat.comprehensionSaved', 'Learning feedback saved.') : ''}</span>
    </fieldset>
  );
}
