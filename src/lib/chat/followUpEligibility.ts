import type { Message } from '@/lib/chatStorage';

/**
 * Pure message classification & contextual follow-up eligibility helpers.
 *
 * Ensures generic follow-up suggestions are never invented when the backend did
 * not supply contextual suggestions, and blocks follow-up chips on welcome,
 * crisis/safety, stopped, error, service-unavailable, and abstention replies.
 */

export const isCrisisAnswer = (content: string): boolean =>
  /🆘/.test(content) ||
  /immediate crisis|crisis, please reach out|helpline|suicide\s*&\s*crisis\s*lifeline/i.test(content);

export const isGreetingOrConversationalMessage = (content?: string, isWelcome?: boolean): boolean => {
  if (isWelcome) return true;
  const trimmed = (content || '').trim();
  if (!trimmed) return true;
  const lower = trimmed.toLowerCase();
  return (
    lower.startsWith('namaste') ||
    lower.startsWith('welcome') ||
    lower.startsWith('a still night to you') ||
    lower.startsWith('good morning') ||
    lower.startsWith('good evening') ||
    lower.startsWith('peace to you') ||
    lower.startsWith('hello') ||
    lower.includes('welcome back to mukthi guru') ||
    lower.includes('what question would you like to explore') ||
    lower.includes('what would you like to pick up today')
  );
};

export const isServiceUnavailableMethod = (method?: unknown): boolean =>
  method === 'first_person_check_unavailable' || method === 'first_person_store_unavailable';

export const isFirstPersonAbstainMessage = (message: Message): boolean => {
  if (message.isFirstPersonAbstain === true) return true;
  if (message.routeDecision === 'first_person_abstain') return true;
  const method = message.verification?.method;
  if (
    method === 'first_person_no_match_abstain' ||
    method === 'first_person_store_unavailable'
  ) {
    return true;
  }
  const content = message.content || '';
  if (
    content.includes('rather say so than improvise one') ||
    content.includes("I don't have a verified verbatim teaching that directly answers this") ||
    content.includes("I don't have a recording that answers this part yet") ||
    content.includes('No verified verbatim teaching')
  ) {
    return true;
  }
  return false;
};

/**
 * Returns only verified, backend-supplied contextual follow-up suggestions for
 * completed eligible answers, or `[]` otherwise.
 */
export const getEligibleFollowUpSuggestions = (
  message: Message,
  isStreaming: boolean,
): string[] => {
  if (message.role !== 'guru' || isStreaming) return [];
  const content = message.content || '';
  if (content.trim().length === 0) return [];
  if (message.isWelcome || message.error || message.blocked) return [];
  if (content.includes('_Stopped by you._')) return [];

  if (
    message.groundingState === 'safety_redirect' ||
    message.groundingState === 'abstained' ||
    message.groundingState === 'system_error'
  ) {
    return [];
  }

  if (
    message.routeDecision === 'safety_redirect' ||
    message.routeDecision === 'first_person_distress_compassion' ||
    message.verification?.method === 'first_person_distress_compassion'
  ) {
    return [];
  }

  if (
    isCrisisAnswer(content) ||
    isFirstPersonAbstainMessage(message) ||
    isServiceUnavailableMethod(message.verification?.method) ||
    isGreetingOrConversationalMessage(content, message.isWelcome)
  ) {
    return [];
  }

  const raw = message.followUpSuggestions;
  if (!Array.isArray(raw) || raw.length === 0) return [];

  const seen = new Set<string>();
  const cleaned: string[] = [];
  for (const item of raw) {
    if (typeof item !== 'string') continue;
    const trimmed = item.trim();
    if (!trimmed || seen.has(trimmed)) continue;
    seen.add(trimmed);
    cleaned.push(trimmed);
  }
  return cleaned;
};
