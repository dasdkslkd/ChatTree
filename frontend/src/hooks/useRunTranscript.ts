import { useEffect, useState } from 'react';
import { runsApi } from '../api/runs';
import { ChatTreeApiError, getApiErrorMessage } from '../api/errors';
import { streamManager } from '../services/streamManager';
import {
  applyTranscriptPatch,
  stateFromTranscriptSnapshot,
  type TranscriptState,
} from '../utils/transcriptItems';

const EMPTY_TRANSCRIPT_STATE: TranscriptState = {
  conversationId: null,
  nodeId: null,
  revision: 0,
  nodeRevisions: {},
  items: [],
};

const TERMINAL_RUN_STATUSES = new Set([
  'completed',
  'failed',
  'cancelled',
  'interrupted',
  'stopped',
]);

export interface RunTranscriptView {
  runId: string | null;
  state: TranscriptState;
  loading: boolean;
  error: string | null;
}

export function useRunTranscript(runId: string | null): RunTranscriptView {
  const [view, setView] = useState<RunTranscriptView>({
    runId: null,
    state: EMPTY_TRANSCRIPT_STATE,
    loading: false,
    error: null,
  });

  useEffect(() => {
    if (!runId) {
      setView({
        runId: null,
        state: EMPTY_TRANSCRIPT_STATE,
        loading: false,
        error: null,
      });
      return;
    }

    const controller = new AbortController();
    setView({
      runId,
      state: EMPTY_TRANSCRIPT_STATE,
      loading: true,
      error: null,
    });

    const follow = async () => {
      try {
        while (!controller.signal.aborted) {
          const snapshot = await runsApi.getTranscript(runId);
          if (controller.signal.aborted) return;
          let current = stateFromTranscriptSnapshot(snapshot);
          setView({ runId, state: current, loading: false, error: null });
          if (TERMINAL_RUN_STATUSES.has(snapshot.status)) {
            const run = await runsApi.get(runId);
            if (controller.signal.aborted) return;
            streamManager.trackRun(run);
            return;
          }

          try {
            for await (const patch of runsApi.streamTranscript(
              runId,
              current.revision,
              { signal: controller.signal },
            )) {
              if (controller.signal.aborted) return;
              const result = applyTranscriptPatch(current, patch);
              if (result.status === 'snapshot_needed') {
                break;
              }
              if (result.status === 'ignored') continue;
              current = result.state;
              setView({ runId, state: current, loading: false, error: null });
            }
          } catch (error) {
            if (controller.signal.aborted) return;
            if (error instanceof ChatTreeApiError && error.status === 409) {
              continue;
            } else {
              throw error;
            }
          }
        }
      } catch (error) {
        if (controller.signal.aborted) return;
        setView((current) => ({
          ...current,
          loading: false,
          error: getApiErrorMessage(error, '加载 subagent 过程失败'),
        }));
      }
    };

    void follow();
    return () => controller.abort();
  }, [runId]);

  return view;
}
