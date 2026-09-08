export const ACTIVE_STREAM_VISIBLE_POLL_MS = 5000;

const RECONNECT_DELAYS_MS = [1000, 2000, 5000, 10000];

export function waitForReconnect(attempt: number, signal: AbortSignal): Promise<void> {
  if (signal.aborted) {
    return Promise.reject(new DOMException('Aborted', 'AbortError'));
  }
  return new Promise((resolve, reject) => {
    const onAbort = () => {
      window.clearTimeout(handle);
      reject(new DOMException('Aborted', 'AbortError'));
    };
    const delay = RECONNECT_DELAYS_MS[Math.min(attempt, RECONNECT_DELAYS_MS.length - 1)];
    const handle = window.setTimeout(() => {
      signal.removeEventListener('abort', onAbort);
      resolve();
    }, delay);
    signal.addEventListener('abort', onAbort, { once: true });
  });
}

export function getActiveStreamPollingDelay(options: {
  activeStreamCount: number;
  documentHidden: boolean;
}): number | null {
  if (options.documentHidden) return null;
  return options.activeStreamCount > 0 ? ACTIVE_STREAM_VISIBLE_POLL_MS : null;
}

export function shouldStartActiveStreamPolling(options: {
  wasActive: boolean;
  isActive: boolean;
  documentHidden: boolean;
}): boolean {
  return !options.documentHidden && !options.wasActive && options.isActive;
}


export function getStreamStatusText(status: string, errorMessage?: string | null): string | null {
  if (status === 'waiting_approval') return '等待工具审批';
  if (status === 'stopping') return '正在停止';
  if (status === 'error') return errorMessage?.trim() || '生成出错';
  if (status === 'stopped') return '已停止';
  return null;
}
