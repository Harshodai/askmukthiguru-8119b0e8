/** Keep the start of a growing answer readable instead of chasing its tail. */
export function readingScrollTop(scrollHeight: number, viewportHeight: number, answerTop?: number): number {
  const bottom = Math.max(0, scrollHeight - viewportHeight);
  return answerTop === undefined ? bottom : Math.min(bottom, Math.max(0, answerTop));
}

export function composerReserve(height: number): number {
  return Math.max(0, height) + 24;
}