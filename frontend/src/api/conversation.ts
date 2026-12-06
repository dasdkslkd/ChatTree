import type { BlobReference } from '../types/message';
import { apiClient } from './client';
import { leaseGuardedFetch } from './leaseFetch';
import { requireSuccessfulResponse } from './errors';
import type { Conversation, ConversationCreateRequest, MultiAgentMode, WorkspaceContext } from '../types/conversation';
import type { NodeUsage, UsageInfo } from '../types/message';

export interface TreeNode {
  id: string;
  parent_id: string | null;
  children_ids: string[];
  user_content: string;
  user_subtype?: string | null;
  assistant_content: string;
  model_id: string | null;
  task_context_mode: 'attached' | 'detached';
  timestamp: number;
  is_current: boolean;
  is_root: boolean;
  total_tokens?: number;
  branch_usage_info?: UsageInfo | null;
  usage?: NodeUsage | null;
}

export interface TreeData {
  root_node_id: string;
  current_node_id: string;
  nodes: TreeNode[];
}

export interface DeleteNodeOptions {
  force?: boolean;
}

export const conversationApi = {
  // 获取对话列表
  list: async (): Promise<Conversation[]> => {
    const response = await apiClient.get('/conversations');
    return response.data;
  },

  get: async (id: string): Promise<Conversation> => (await apiClient.get(`/conversations/${encodeURIComponent(id)}`)).data,

  // 创建对话
  create: async (data: ConversationCreateRequest = {}): Promise<Conversation> => {
    const response = await apiClient.post('/conversations', data);
    return response.data;
  },

  resolveProjectFolder: async (path: string): Promise<WorkspaceContext> => {
    const response = await apiClient.post('/projects/folders/resolve', { path });
    return response.data;
  },

  openSidebar: async (conversationId: string): Promise<Conversation> => {
    const response = await apiClient.post(`/conversations/${encodeURIComponent(conversationId)}/sidebar`);
    return response.data;
  },

  // 删除对话
  delete: async (id: string): Promise<void> => {
    await apiClient.delete(`/conversations/${id}`);
  },

  // 切换节点
  switchNode: async (conversationId: string, nodeId: string): Promise<void> => {
    await apiClient.post(`/conversations/${conversationId}/switch/${nodeId}`);
  },

  // 获取会话树结构
  getTree: async (conversationId: string): Promise<TreeData> => {
    const response = await apiClient.get(`/conversations/${conversationId}/tree`);
    return response.data;
  },

  // 更新对话标题
  updateTitle: async (id: string, title: string): Promise<void> => {
    await apiClient.patch(`/conversations/${id}`, { title });
  },

  generateTitle: async (id: string, content: string): Promise<string | null> => {
    const response = await apiClient.post<{ title: string | null }>(
      `/conversations/${encodeURIComponent(id)}/title/generate`,
      { content: Array.from(content).slice(0, 4000).join('') },
    );
    return response.data.title;
  },

  updateModel: async (
    id: string,
    modelId: string,
    providerId: string,
    reasoningEffort?: string | null,
    thinkingEnabled?: boolean | null,
  ): Promise<void> => {
    await apiClient.patch(`/conversations/${id}/model`, {
      model_id: modelId,
      provider_id: providerId,
      reasoning_effort: reasoningEffort ?? null,
      thinking_enabled: thinkingEnabled ?? null,
    });
  },

  updateMultiAgentMode: async (
    id: string,
    multiAgentMode: MultiAgentMode,
  ): Promise<void> => {
    await apiClient.patch(`/conversations/${id}/multi-agent-mode`, {
      multi_agent_mode: multiAgentMode,
    });
  },

  compact: async (
    id: string,
    data: { custom_instructions?: string | null; model_id?: string | null; provider_id?: string | null; messages_to_keep?: number | null } = {},
  ): Promise<{ conversation_id: string; node_id: string; pre_tokens?: number; tokens_used?: number; trigger?: string }> => {
    const response = await apiClient.post(`/conversations/${id}/compact`, data, { timeout: 1200000 });
    return response.data;
  },

  // 上传导入文件
  uploadImport: async (
    conversationId: string,
    file: File,
  ): Promise<{ filename: string; size: number; kind: 'file' | 'image'; mime_type: string | null; blob: BlobReference }> => {
    const formData = new FormData();
    formData.append('file', file);
    const response = await apiClient.post(`/conversations/${conversationId}/imports`, formData, {
      headers: { 'Content-Type': 'multipart/form-data' },
    });
    return response.data;
  },

  fetchImportBlob: async (
    conversationId: string,
    filename: string,
    signal?: AbortSignal,
  ): Promise<Blob> => {
    const response = await leaseGuardedFetch(
      `/conversations/${conversationId}/imports/${encodeURIComponent(filename)}`,
      { signal },
    );
    await requireSuccessfulResponse(response);
    return response.blob();
  },

  fetchAttachmentBlob: async (
    conversationId: string,
    blobId: string,
    signal?: AbortSignal,
  ): Promise<Blob> => {
    const response = await leaseGuardedFetch(
      `/conversations/${conversationId}/attachments/${blobId}`, { signal },
    );
    await requireSuccessfulResponse(response);
    return response.blob();
  },

  deleteNode: async (conversationId: string, nodeId: string, options: DeleteNodeOptions = {}): Promise<{ deleted_node_id: string; new_current_node_id: string; parent_node_id: string }> => {
    const response = await apiClient.delete(`/conversations/${conversationId}/nodes/${nodeId}`, {
      params: options.force ? { force: true } : undefined,
    });
    return response.data;
  },
};
