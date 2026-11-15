import { apiClient } from './client';
import type { SendMessageRequest } from '../types/message';

export interface ConversationGoal {
  goal_id: string;
  revision: number;
  node_id: string;
  objective: string;
  status: 'active' | 'paused' | 'blocked' | 'usage_limited' | 'budget_limited' | 'complete';
  token_budget: number | null;
  tokens_used: number;
  time_used_seconds: number;
  active_since: number | null;
  updated_at: number;
  reason: string;
  supervision_accepted?: boolean;
}

export interface QueuedSubmission {
  id: string;
  conversation_id: string;
  request: SendMessageRequest;
  blocking_run_ids: string[];
  error: string | null;
}

export interface ExecutionSnapshot {
  goal: ConversationGoal | null;
  queued_messages: QueuedSubmission[];
}

const path = (conversationId: string) => `/conversations/${encodeURIComponent(conversationId)}`;
const queuePath = (conversationId: string, id: string) => `${path(conversationId)}/messages/queue/${encodeURIComponent(id)}`;

export const executionApi = {
  get: async (conversationId: string): Promise<ExecutionSnapshot> => (await apiClient.get(`${path(conversationId)}/execution`)).data,
  setGoal: async (conversationId: string, request: SendMessageRequest, tokenBudget: number | null, replace: boolean): Promise<ExecutionSnapshot> =>
    (await apiClient.put(`${path(conversationId)}/goal`, { request, token_budget: tokenBudget, replace })).data,
  setGoalStatus: async (conversationId: string, status: 'active' | 'paused'): Promise<ExecutionSnapshot> =>
    (await apiClient.patch(`${path(conversationId)}/goal`, { status })).data,
  clearGoal: async (conversationId: string): Promise<ExecutionSnapshot> =>
    (await apiClient.delete(`${path(conversationId)}/goal`)).data,
  enqueue: async (conversationId: string, id: string, request: SendMessageRequest, blockingRunIds: string[]): Promise<ExecutionSnapshot> =>
    (await apiClient.post(`${path(conversationId)}/messages/queue`, { id, request, blocking_run_ids: blockingRunIds })).data,
  editQueued: async (conversationId: string, id: string, content: string): Promise<ExecutionSnapshot> =>
    (await apiClient.patch(queuePath(conversationId, id), { content })).data,
  deleteQueued: async (conversationId: string, id: string): Promise<ExecutionSnapshot> =>
    (await apiClient.delete(queuePath(conversationId, id))).data,
  steerQueued: async (conversationId: string, id: string, expectedRunId: string): Promise<ExecutionSnapshot> =>
    (await apiClient.post(`${queuePath(conversationId, id)}/steer`, { expected_run_id: expectedRunId })).data,
};
