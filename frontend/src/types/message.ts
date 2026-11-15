export interface BlobReference {
  blob_id: string;
  byte_size: number;
  char_count: number | null;
  mime_type: string;
  compression: 'gzip';
}

export interface AttachmentReference {
  filename: string;
  blob: BlobReference;
}

export type MessageRole = 'user' | 'notify' | 'assistant' | 'system' | 'tool';

export interface GenerationInfo {
  duration_ms: number;  // 生成用时（毫秒）
  status: 'completed' | 'error' | 'stopped';  // 生成状态
  error_message?: string | null;  // 错误信息
  finish_reason?: string | null;  // 上游结束原因
  tokens_used?: number;  // 使用的token数
  usage_info?: UsageInfo | null;
}

export type TaskContextMode = 'attached' | 'detached';

export interface InputTokenBreakdown {
  history: number;
  user_input: number;
  system_prompt: number;
  dynamic_prompt: number;
  tool_schema: number;
}

export interface UsageInfo {
  input_tokens?: number;
  output_tokens?: number;
  total_tokens?: number;
  cached_tokens?: number;
  reasoning_tokens?: number;
  cache_creation_input_tokens?: number;
  cache_read_input_tokens?: number;
  input_breakdown?: InputTokenBreakdown;
  source?: string;
  raw?: Record<string, unknown>;
}

export interface GenerationRate {
  instant: number;
  low: number;
  peak: number;
  avg: number;
}

export interface NodeUsage {
  turn_usage?: UsageInfo;
  branch_usage?: UsageInfo;
  active_context_usage?: UsageInfo;
}

export interface Message {
  id: string;
  role: MessageRole;
  content: string;
  subtype?: string | null;
  node_id: string;
  parent_node_id?: string;
  parent_id?: string;
  model?: string;
  tokens_used?: number;
  branch_total_tokens?: number;
  branch_usage_info?: UsageInfo | null;
  context_usage?: NodeUsage | null;
  timestamp: number;
  generation_info?: GenerationInfo | null;  // 生成信息（仅助手消息有）
  name?: string;
  tool_calls?: unknown[];
  tool_call_id?: string;
  reasoning?: string;
  compact_metadata?: {
    trigger?: 'manual' | 'auto' | string;
    pre_tokens?: number;
    messages_to_keep?: number;
    last_pre_compact_message_id?: string;
    restored_files?: Array<{
      filename: string;
      content?: string;
      truncated?: boolean;
    }>;
  } | null;
  is_visible_in_transcript_only?: boolean;
  import_files?: AttachmentReference[];
  image_refs?: AttachmentReference[];
  tool_permission_mode?: ToolPermissionMode | null;
  task_context_mode?: TaskContextMode | null;
}

export interface SendMessageRequest {
  content: string;
  parent_node_id: string;
  focus_new_node?: boolean;
  model_id?: string;
  provider_id?: string;
  reasoning_effort?: string | null;
  thinking_enabled?: boolean | null;
  tool_permission_mode?: ToolPermissionMode;
  task_context_mode?: TaskContextMode;
  import_files?: Array<{ filename: string; blob?: BlobReference }>;
  image_refs?: AttachmentReference[];
}

export type ToolPermissionMode = 'auto_approve' | 'full_allow' | 'modify_only' | 'ask_always' | 'plan' | 'supervised';
