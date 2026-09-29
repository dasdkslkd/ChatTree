import type { TranscriptPage } from '../types/transcript';
import { ChatTreeApiError } from '../api/errors';
import { waitForReconnect } from '../utils/streaming';

export type TranscriptRequestTarget = {
  conversationId: string;
  tipNodeId: string;
  beforeNodeId?: string;
};

type TranscriptRequestCoordinatorOptions = {
  fetchSnapshot: (
    conversationId: string,
    tipNodeId: string,
    signal: AbortSignal,
    beforeNodeId?: string,
  ) => Promise<TranscriptPage>;
  getVisibleTarget: () => TranscriptRequestTarget | null;
  onLoadingChange: (loading: boolean) => void;
  onSnapshot: (snapshot: TranscriptPage, older: boolean) => void;
  onErrorChange: (error: unknown | null) => void;
};

type ActiveTranscriptRequest = TranscriptRequestTarget & {
  controller: AbortController;
  promise: Promise<void>;
};

function targetsMatch(
  left: TranscriptRequestTarget | null,
  right: TranscriptRequestTarget,
): boolean {
  return left?.conversationId === right.conversationId
    && left.tipNodeId === right.tipNodeId;
}

function isCancellationError(error: unknown): boolean {
  if (!error || typeof error !== 'object') return false;
  const candidate = error as { name?: string; code?: string };
  return candidate.name === 'AbortError' || candidate.code === 'ERR_CANCELED';
}

export function createTranscriptRequestCoordinator(
  options: TranscriptRequestCoordinatorOptions,
) {
  const active = new Map<string, ActiveTranscriptRequest>();

  const isVisible = (request: TranscriptRequestTarget) => (
    targetsMatch(options.getVisibleTarget(), request)
  );

  const ownsRequest = (request: ActiveTranscriptRequest) => active.get(request.beforeNodeId ?? '') === request;

  const canCommit = (request: ActiveTranscriptRequest) => (
    !request.controller.signal.aborted
    && ownsRequest(request)
    && isVisible(request)
  );

  const cancelActive = () => {
    for (const request of active.values()) request.controller.abort();
    active.clear();
  };

  const request = (target: TranscriptRequestTarget): Promise<void> => {
    for (const pending of active.values()) {
      if (!targetsMatch(pending, target)) {
        cancelActive();
        break;
      }
    }
    const key = target.beforeNodeId ?? '';
    const pending = active.get(key);
    if (pending) return pending.promise;

    const controller = new AbortController();
    const current = {
      ...target,
      controller,
      promise: Promise.resolve(),
    } satisfies ActiveTranscriptRequest;
    active.set(key, current);

    current.promise = Promise.resolve()
      .then(async () => {
        let retryAttempt = 0;
        while (canCommit(current)) {
          let snapshot: TranscriptPage;
          try {
            snapshot = await options.fetchSnapshot(
              current.conversationId,
              current.tipNodeId,
              controller.signal,
              current.beforeNodeId,
            );
          } catch (error) {
            if (!canCommit(current) || !(error instanceof ChatTreeApiError) || !error.retryable) throw error;
            // 运行终态不会再触发活动轮询；当前快照请求负责完成自己的网络恢复。
            options.onErrorChange(error);
            await waitForReconnect(retryAttempt++, controller.signal);
            continue;
          }
          if (!canCommit(current)) return;
          if (
            snapshot.conversation_id !== current.conversationId
            || snapshot.node_id !== current.tipNodeId
          ) return;
          options.onSnapshot(snapshot, Boolean(current.beforeNodeId));
          if (canCommit(current)) options.onErrorChange(null);
          return;
        }
      })
      .catch((error: unknown) => {
        if (controller.signal.aborted || isCancellationError(error)) return;
        if (canCommit(current)) options.onErrorChange(error);
      })
      .finally(() => {
        controller.abort();
        if (!ownsRequest(current)) return;
        active.delete(key);
        if (isVisible(current)) options.onLoadingChange(active.size > 0);
      });

    if (canCommit(current)) options.onLoadingChange(true);
    if (canCommit(current)) options.onErrorChange(null);
    return current.promise;
  };

  return { request, cancelActive };
}

export type TranscriptRequestCoordinator = ReturnType<typeof createTranscriptRequestCoordinator>;
