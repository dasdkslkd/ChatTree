import { apiClient } from './client';
import type { SendMessageRequest } from '../types/message';
import type { TranscriptPatch } from '../types/transcript';
import type { RunRecord } from '../types/run';
import { perfNow, recordSpan } from '../perf/marks';
import { leaseGuardedFetch } from './leaseFetch';
import { parseTranscriptPatchSseResponse } from './runs';
import type { RunStartResponse } from './runs';
import {
  ChatTreeApiError,
} from './errors';

export type FileSnapshot = { before: string; after: string; existed: boolean };

export type ToolResultSlice = {
  tool_result_id: string;
  tool_name?: string | null;
  diff_before?: Record<string, FileSnapshot> | null;
  offset: number;
  limit: number;
  next_offset?: number | null;
  total_chars: number;
  content: string;
};

export interface ActiveStreamInfo extends Omit<RunRecord, 'run_id' | 'kind' | 'status'> {
  run_id: string;
  node_id: string | null;
  kind: RunRecord['kind'];
  status: RunRecord['status'];
  done: boolean;
  stream_url?: string;
}

export type MessageRunStartResponse = RunStartResponse;

export type PlanActionStreamOptions = {
  signal?: AbortSignal;
};

export type ToolApprovalDecisionResponse = {
  tool_call_id: string;
  status: 'approved' | 'denied' | 'expired' | 'cancelled';
  scope: 'once' | 'session' | null;
};

async function* postPlanActionStream(
  conversationId: string,
  planId: string,
  action: 'answer' | 'approve' | 'reject',
  body: Record<string, unknown>,
  options: PlanActionStreamOptions = {},
): AsyncGenerator<TranscriptPatch, void> {
  const started = perfNow();
  const response = await leaseGuardedFetch(
    `/conversations/${encodeURIComponent(conversationId)}/plans/${encodeURIComponent(planId)}/${action}`,
    {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
      signal: options.signal,
    },
  );
  recordSpan('stream.fetch', started, {
    conversation_id: conversationId,
    plan_id: planId,
    route: `plans.${action}`,
  });
  yield* parseTranscriptPatchSseResponse(response, {
    conversation_id: conversationId,
    plan_id: planId,
    route: `plans.${action}`,
  });
}

export const messageApi = {
  steer: async (
    conversationId: string,
    data: Pick<SendMessageRequest, 'content' | 'import_files' | 'image_refs'> & { expected_run_id: string; message_id: string },
  ): Promise<{ message_id: string; run_id: string; status: 'accepted' }> => {
    const response = await apiClient.post(`/conversations/${encodeURIComponent(conversationId)}/messages/steer`, data);
    return response.data;
  },
  startRun: async (
    conversationId: string,
    data: SendMessageRequest,
    idempotencyKey: string,
    signal?: AbortSignal,
  ): Promise<MessageRunStartResponse> => {
    const submit = () => apiClient.post<MessageRunStartResponse>(
      `/conversations/${encodeURIComponent(conversationId)}/messages/runs`,
      data,
      { headers: { 'Idempotency-Key': idempotencyKey }, signal },
    );
    try {
      return (await submit()).data;
    } catch (error) {
      if (!(error instanceof ChatTreeApiError) || !error.retryable || signal?.aborted) {
        throw error;
      }
      return (await submit()).data;
    }
  },

  getActiveStreams: async (conversationId: string): Promise<ActiveStreamInfo[]> => {
    const response = await apiClient.get('/runs/active', { params: { conversation_id: conversationId } });
    return response.data;
  },

  getAllActiveStreams: async (): Promise<ActiveStreamInfo[]> => {
    const response = await apiClient.get('/runs/active');
    return response.data;
  },

  answerPlanQuestion: async function* (
    conversationId: string,
    planId: string,
    toolCallId: string,
    answers: string[],
    options: PlanActionStreamOptions = {},
  ): AsyncGenerator<TranscriptPatch, void> {
    yield* postPlanActionStream(conversationId, planId, 'answer', { tool_call_id: toolCallId, answers }, options);
  },

  approvePlan: async function* (
    conversationId: string,
    planId: string,
    toolCallId: string,
    options: PlanActionStreamOptions = {},
  ): AsyncGenerator<TranscriptPatch, void> {
    yield* postPlanActionStream(conversationId, planId, 'approve', { tool_call_id: toolCallId }, options);
  },

  rejectPlan: async function* (
    conversationId: string,
    planId: string,
    toolCallId: string,
    feedback: string,
    options: PlanActionStreamOptions = {},
  ): AsyncGenerator<TranscriptPatch, void> {
    yield* postPlanActionStream(conversationId, planId, 'reject', { tool_call_id: toolCallId, feedback }, options);
  },

  approveTool: async (
    conversationId: string,
    toolCallId: string,
    nodeId: string,
    scope: 'once' | 'session' = 'once',
  ): Promise<ToolApprovalDecisionResponse> => {
    const response = await apiClient.post<ToolApprovalDecisionResponse>(
      `/tool-approvals/tool-calls/${encodeURIComponent(toolCallId)}/decide`,
      { decision: 'approve', conversation_id: conversationId, node_id: nodeId, scope },
    );
    return response.data;
  },

  rejectTool: async (
    conversationId: string,
    toolCallId: string,
    nodeId: string,
  ): Promise<ToolApprovalDecisionResponse> => {
    const response = await apiClient.post<ToolApprovalDecisionResponse>(
      `/tool-approvals/tool-calls/${encodeURIComponent(toolCallId)}/decide`,
      { decision: 'deny', conversation_id: conversationId, node_id: nodeId, scope: 'once' },
    );
    return response.data;
  },

  // 读取持久化工具结果切片
  getToolResult: async (
    conversationId: string,
    toolResultId: string,
    offset = 0,
    limit = 16000,
  ): Promise<ToolResultSlice> => {
    const response = await apiClient.get(`/tool-results/${encodeURIComponent(toolResultId)}`, {
      params: { conversation_id: conversationId, offset, limit },
    });
    return response.data;
  },

};
