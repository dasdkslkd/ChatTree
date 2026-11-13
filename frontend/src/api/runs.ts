import { apiClient } from './client';
import type { TranscriptPatch, TranscriptSnapshot } from '../types/transcript';
import type { ToolPermissionMode } from '../types/message';
import type { RunRecord, RunStreamEvent } from '../types/run';
import { perfNow, recordMark, recordSpan } from '../perf/marks';
import { leaseGuardedFetch } from './leaseFetch';
import {
  apiErrorFromResponse,
  normalizeFetchError,
  unexpectedApiResponse,
} from './errors';

export type RunStartResponse = {
  run_id: string;
  created: boolean;
  status: RunRecord['status'];
  kind: RunRecord['kind'];
  anchor_node_id: string | null;
  target_node_id: string | null;
};

export type RunAttachOptions = {
  signal?: AbortSignal;
};

export interface RunTranscriptSnapshot extends TranscriptSnapshot {
  scope: 'run';
  run_id: string;
  status: RunRecord['status'];
}

async function acquireSseReader(
  response: Response,
): Promise<ReadableStreamDefaultReader<Uint8Array>> {
  try {
    if (!response.ok) {
      throw await apiErrorFromResponse(response);
    }
    const reader = response.body?.getReader();
    if (!reader) {
      throw unexpectedApiResponse(
        response.status,
        new Error('Response body is not readable'),
      );
    }
    return reader;
  } catch (error) {
    try {
      await response.body?.cancel();
    } catch {
      // The transport may already have closed or cancelled the body.
    }
    throw normalizeFetchError(error);
  }
}

export async function* parseSseResponse(
  response: Response,
  perfAttrs: Record<string, unknown> = {},
): AsyncGenerator<unknown, void> {
  const reader = await acquireSseReader(response);
  recordMark('stream.response_headers', { ...perfAttrs, status: response.status });
  const decoder = new TextDecoder();
  let buffer = '';
  let eventCount = 0;
  let firstChunk = true;
  try {
    while (true) {
      const readStarted = perfNow();
      let readResult: ReadableStreamReadResult<Uint8Array>;
      try {
        readResult = await reader.read();
      } catch (error) {
        throw normalizeFetchError(error);
      }
      const { done, value } = readResult;
      recordSpan('stream.reader_read', readStarted, { ...perfAttrs, done, bytes: value?.byteLength ?? 0 });
      if (done) {
        buffer += decoder.decode();
        break;
      }
      if (firstChunk) {
        firstChunk = false;
        recordMark('stream.first_bytes', { ...perfAttrs, bytes: value?.byteLength ?? 0 });
      }
      buffer += decoder.decode(value, { stream: true });
      const parts = buffer.split('\n\n');
      buffer = parts.pop() || '';
      for (const part of parts) {
        const trimmed = part.trim();
        if (!trimmed.startsWith('data:')) continue;
        const data = trimmed.slice(5).trimStart();
        if (data === '[DONE]') {
          recordMark('stream.done', { ...perfAttrs, event_count: eventCount });
          return;
        }
        const parseStarted = perfNow();
        let parsed: unknown;
        try {
          parsed = JSON.parse(data);
        } catch (error) {
          recordMark('stream.parse_error', { ...perfAttrs });
          throw unexpectedApiResponse(response.status, error);
        }
        eventCount += 1;
        recordSpan('stream.parse_event', parseStarted, {
          ...perfAttrs,
          event_type: (parsed as { type?: unknown })?.type,
          revision: (parsed as { revision?: unknown })?.revision,
          operation_count: (parsed as { operations?: unknown[] })?.operations?.length ?? 0,
        });
        yield parsed;
      }
    }

    const finalPart = buffer.trim();
    if (finalPart.startsWith('data:')) {
      const data = finalPart.slice(5).trimStart();
      if (data === '[DONE]') {
        recordMark('stream.done', { ...perfAttrs, event_count: eventCount });
        return;
      }
      try {
        const parsed = JSON.parse(data) as unknown;
        eventCount += 1;
        yield parsed;
      } catch (error) {
        recordMark('stream.parse_error', { ...perfAttrs, final_buffer: true });
        throw unexpectedApiResponse(response.status, error);
      }
    }
    throw unexpectedApiResponse(
      response.status,
      new Error('SSE stream ended before data:[DONE]'),
    );
  } finally {
    try {
      await reader.cancel();
    } catch {
      // The reader may already be closed or cancelled.
    }
  }
}

export async function* parseTranscriptPatchSseResponse(
  response: Response,
  perfAttrs: Record<string, unknown> = {},
): AsyncGenerator<TranscriptPatch, void> {
  for await (const chunk of parseSseResponse(response, perfAttrs)) {
    const payload = chunk as { type?: unknown };
    if (payload?.type !== 'transcript_patch') {
      throw unexpectedApiResponse(
        response.status,
        new Error('SSE stream returned a non transcript_patch event'),
      );
    }
    yield chunk as TranscriptPatch;
  }
}

export async function* parseRunStreamSseResponse(
  response: Response,
  perfAttrs: Record<string, unknown> = {},
): AsyncGenerator<RunStreamEvent, void> {
  for await (const chunk of parseSseResponse(response, perfAttrs)) {
    const payload = chunk as { type?: unknown; run?: unknown };
    if (
      payload?.type !== 'transcript_patch'
      && !((payload?.type === 'run_discovered' || payload?.type === 'run_updated') && payload.run && typeof payload.run === 'object')
    ) {
      throw unexpectedApiResponse(
        response.status,
        new Error('SSE stream returned an unsupported run event'),
      );
    }
    yield chunk as RunStreamEvent;
  }
}

export const runsApi = {
  updatePermissionMode: async (runId: string, mode: ToolPermissionMode): Promise<RunRecord> => {
    const response = await apiClient.patch<RunRecord>(`/runs/${encodeURIComponent(runId)}/permission-mode`, {
      permission_mode: mode,
    });
    return response.data;
  },

  get: async (runId: string): Promise<RunRecord> => {
    const response = await apiClient.get(`/runs/${encodeURIComponent(runId)}`);
    return response.data;
  },

  getTranscript: async (runId: string): Promise<RunTranscriptSnapshot> => {
    const response = await apiClient.get<RunTranscriptSnapshot>(
      `/runs/${encodeURIComponent(runId)}/transcript`,
    );
    return response.data;
  },

  streamTranscript: async function* (
    runId: string,
    fromRevision: number,
    options: RunAttachOptions,
  ): AsyncGenerator<TranscriptPatch, void> {
    const { signal } = options;
    const started = perfNow();
    const query = new URLSearchParams({ from_revision: String(fromRevision) });
    const response = await leaseGuardedFetch(
      `/runs/${encodeURIComponent(runId)}/transcript/events?${query.toString()}`,
      { signal },
    );
    recordSpan('stream.fetch', started, { run_id: runId, route: 'runs.transcript.events' });
    yield* parseTranscriptPatchSseResponse(response, {
      run_id: runId,
      route: 'runs.transcript.events',
    });
  },

  attach: async function* (
    runId: string,
    options: RunAttachOptions,
  ): AsyncGenerator<RunStreamEvent, void> {
    let visibilityController = new AbortController();
    const handleVisibilityChange = () => visibilityController.abort();
    document.addEventListener('visibilitychange', handleVisibilityChange);
    try {
      while (!options.signal?.aborted) {
        const signal = options.signal
          ? AbortSignal.any([options.signal, visibilityController.signal])
          : visibilityController.signal;
        const started = perfNow();
        const query = new URLSearchParams({ include_transcript: String(!document.hidden) });
        try {
          const response = await leaseGuardedFetch(
            `/runs/${encodeURIComponent(runId)}/events?${query}`,
            { signal },
          );
          recordSpan('stream.fetch', started, { run_id: runId, route: 'runs.events' });
          for await (const event of parseRunStreamSseResponse(response, { run_id: runId, route: 'runs.events' })) {
            if (signal.aborted) break;
            yield event;
          }
          if (!visibilityController.signal.aborted) return;
        } catch (error) {
          if (!visibilityController.signal.aborted || options.signal?.aborted) throw error;
        }
        visibilityController = new AbortController();
      }
    } finally {
      document.removeEventListener('visibilitychange', handleVisibilityChange);
    }
  },

  stop: async (runId: string): Promise<void> => {
    await apiClient.post(`/runs/${encodeURIComponent(runId)}/stop`);
  },

  retry: async (runId: string): Promise<RunStartResponse> => {
    const response = await apiClient.post<RunStartResponse>(`/runs/${encodeURIComponent(runId)}/retry`);
    return response.data;
  },

  observe: async (runId: string): Promise<RunRecord> => {
    const response = await apiClient.post<RunRecord>(`/runs/${encodeURIComponent(runId)}/observe`);
    return response.data;
  },

};
