import { afterEach, describe, expect, it, vi } from 'vitest';
import { downloadBlob } from './downloadBlob';

describe('downloadBlob', () => {
  afterEach(() => {
    vi.useRealTimers();
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
    document.body.replaceChildren();
  });

  it('keeps the URL through the click turn and revokes it after the delay', () => {
    vi.useFakeTimers();
    const objectUrl = 'blob:private-export';
    const createObjectURL = vi.fn(() => objectUrl);
    const revokeObjectURL = vi.fn();
    vi.stubGlobal(
      'URL',
      { createObjectURL, revokeObjectURL } as unknown as typeof URL,
    );
    let connectedAtClick = false;
    let hrefAtClick = '';
    const click = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(function (
      this: HTMLAnchorElement,
    ) {
      connectedAtClick = this.isConnected;
      hrefAtClick = this.href;
    });

    downloadBlob(new Blob(['synthetic export']), 'account-export.json');

    expect(createObjectURL).toHaveBeenCalledOnce();
    expect(click).toHaveBeenCalledOnce();
    expect(connectedAtClick).toBe(true);
    expect(hrefAtClick).toBe(objectUrl);
    expect(revokeObjectURL).not.toHaveBeenCalled();
    expect(document.querySelector('a[download="account-export.json"]')).toBeNull();

    vi.advanceTimersByTime(999);
    expect(revokeObjectURL).not.toHaveBeenCalled();
    vi.advanceTimersByTime(1);
    expect(revokeObjectURL).toHaveBeenCalledExactlyOnceWith(objectUrl);
  });
});
