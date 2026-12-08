/**
 * Frame-batched stream buffer for rendering incoming SSE text chunks once per
 * animation frame without artificial character-per-second throttling.
 *
 * Also cancels any queued frame cleanly when streaming stops, fails,
 * completes, or unmounts so late frames cannot mutate finished/unmounted state.
 */

export interface FrameBatchedStreamBufferOptions {
  /** Called with the accumulated text once per animation frame (or immediately on final flush). */
  onFlush: (accumulatedText: string) => void;
  /** Optional custom frame scheduler (defaults to requestAnimationFrame / setTimeout fallback). */
  scheduleFrame?: (callback: () => void) => number;
  /** Optional custom frame canceller (defaults to cancelAnimationFrame / clearTimeout fallback). */
  cancelFrame?: (handle: number) => void;
}

const defaultScheduleFrame = (callback: () => void): number => {
  if (typeof requestAnimationFrame === 'function') {
    return requestAnimationFrame(() => callback());
  }
  return setTimeout(callback, 16) as unknown as number;
};

const defaultCancelFrame = (handle: number): void => {
  if (typeof cancelAnimationFrame === 'function') {
    cancelAnimationFrame(handle);
    return;
  }
  clearTimeout(handle);
};

export class FrameBatchedStreamBuffer {
  private readonly onFlush: (accumulatedText: string) => void;
  private readonly scheduleFrameFn: (callback: () => void) => number;
  private readonly cancelFrameFn: (handle: number) => void;
  private accumulatedText = '';
  private frameHandle: number | null = null;
  private cancelled = false;

  constructor(options: FrameBatchedStreamBufferOptions) {
    this.onFlush = options.onFlush;
    this.scheduleFrameFn = options.scheduleFrame ?? defaultScheduleFrame;
    this.cancelFrameFn = options.cancelFrame ?? defaultCancelFrame;
  }

  /** Append received chunk text and schedule at most one frame flush per animation frame. */
  public push(chunk: string): void {
    if (this.cancelled || !chunk) return;
    this.accumulatedText += chunk;
    if (this.frameHandle !== null) return;

    this.frameHandle = this.scheduleFrameFn(() => {
      this.frameHandle = null;
      if (this.cancelled) return;
      this.onFlush(this.accumulatedText);
    });
  }

  /** Flush authoritative final text immediately and clear any queued frame. */
  public flushFinal(authoritativeText?: string): string {
    this.clearPendingFrame();
    if (typeof authoritativeText === 'string') {
      this.accumulatedText = authoritativeText;
    }
    if (!this.cancelled) {
      this.onFlush(this.accumulatedText);
    }
    return this.accumulatedText;
  }

  /** Cancel any queued animation frame and ignore subsequent chunks for this turn. */
  public cancel(): void {
    this.cancelled = true;
    this.clearPendingFrame();
  }

  /** Reset buffer state so it can be reused if needed. */
  public reset(initialText = ''): void {
    this.clearPendingFrame();
    this.cancelled = false;
    this.accumulatedText = initialText;
  }

  public isPending(): boolean {
    return this.frameHandle !== null;
  }

  public isCancelled(): boolean {
    return this.cancelled;
  }

  public getText(): string {
    return this.accumulatedText;
  }

  private clearPendingFrame(): void {
    if (this.frameHandle !== null) {
      this.cancelFrameFn(this.frameHandle);
      this.frameHandle = null;
    }
  }
}
