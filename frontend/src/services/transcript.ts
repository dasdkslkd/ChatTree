import { apiClient } from '../api/client';
import type { TranscriptPage } from '../types/transcript';
import type { AxiosInstance } from 'axios';

type TranscriptApiClient = Pick<AxiosInstance, 'get'>;

export function createTranscriptService(client: TranscriptApiClient) {
  return {
    async fetchBranchSnapshot(
      conversationId: string,
      tipNodeId: string,
      signal?: AbortSignal,
      beforeNodeId?: string,
    ): Promise<TranscriptPage> {
      const response = await client.get<TranscriptPage>(
        `/conversations/${encodeURIComponent(conversationId)}/transcript`,
        { ...(signal ? { signal } : {}), params: { node_id: tipNodeId, ...(beforeNodeId ? { before: beforeNodeId } : {}) } },
      );
      return response.data;
    },
  };
}

export const transcriptService = createTranscriptService(apiClient);
