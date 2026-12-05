/**
 * Pure scroll-position calculations for reader-controlled answer scrolling.
 *
 * Policy:
 * - Reveal the beginning of a newly arriving answer at most once per turn.
 * - Never chase the growing bottom of an answer once its start is visible.
 * - Reserve the measured composer dock height (+ cookie banner when present)
 *   so last lines, sources, and Retry actions clear the fixed bottom dock.
 */

export interface ScrollerGeometry {
  scrollTop: number;
  scrollHeight: number;
  clientHeight: number;
}

/** Minimum distance (px) preserved between scroll container content and viewport bottom. */
export const MIN_COMPOSER_RESERVE_PX = 160;

/** Extra breathing room (px) added above the measured dock height. */
export const COMPOSER_CLEARANCE_BUFFER_PX = 16;

/** Compute bottom padding needed in the message scroller for a measured dock element. */
export function computeComposerReservePx(dockHeightPx: number): number {
  if (!Number.isFinite(dockHeightPx) || dockHeightPx <= 0) {
    return MIN_COMPOSER_RESERVE_PX;
  }
  return Math.max(MIN_COMPOSER_RESERVE_PX, Math.ceil(dockHeightPx) + COMPOSER_CLEARANCE_BUFFER_PX);
}

/** Compute FloatingActionButton bottom offset so it never collides with the composer dock. */
export function computeScrollFabBottomPx(dockHeightPx: number): number {
  const safeDock = Number.isFinite(dockHeightPx) && dockHeightPx > 0 ? Math.ceil(dockHeightPx) : 0;
  return Math.max(96, safeDock + 12);
}

/** True when the reader's viewport bottom is within thresholdPx of the scrollable end. */
export function isScrollerNearBottom(
  geometry: ScrollerGeometry,
  thresholdPx = 96,
): boolean {
  const distanceFromBottom =
    geometry.scrollHeight - geometry.scrollTop - geometry.clientHeight;
  return distanceFromBottom <= thresholdPx;
}

/**
 * Compute a scrollTop that brings a newly started answer element's top into view
 * near the upper portion of the viewport without overshooting past the answer start
 * or pinning to the growing bottom.
 *
 * Returns `null` if the answer top is already comfortably visible or geometry is invalid.
 */
export function computeRevealAnswerScrollTop(
  containerRect: Pick<DOMRect, 'top' | 'height'>,
  targetRect: Pick<DOMRect, 'top' | 'height'>,
  currentScrollTop: number,
  maxScrollTop: number,
  topPaddingPx = 20,
  bottomMarginPx = 24,
): number | null {
  if (containerRect.height <= 0) return null;

  const targetOffsetInViewport = targetRect.top - containerRect.top;
  const comfortableBottom = Math.max(topPaddingPx + 48, containerRect.height - bottomMarginPx);

  // Already inside the comfortable visible reading zone near top/upper viewport.
  if (targetOffsetInViewport >= topPaddingPx && targetOffsetInViewport <= comfortableBottom) {
    return null;
  }

  const desiredScrollTop = currentScrollTop + targetOffsetInViewport - topPaddingPx;
  const clamped = Math.max(0, Math.min(maxScrollTop, Math.round(desiredScrollTop)));

  if (Math.abs(clamped - currentScrollTop) < 2) {
    return null;
  }
  return clamped;
}
