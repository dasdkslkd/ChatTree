import type { AttachmentReference, GenerationRate, UsageInfo } from './message';

export type TranscriptItemType =
  | 'user_message'
  | 'sidebar_notification'
  | 'assistant_process'
  | 'assistant_answer'
  | 'plan_question'
  | 'plan_approval'
  | 'tool_approval'
  | 'task_notification'
  | 'compact'
  | 'prune_summary'
  | 'run_status';

type NullableId = string | null;

interface TranscriptItemBase {
  id: string;
  type: TranscriptItemType;
  conversation_id: string;
}

export interface UserMessageItem extends TranscriptItemBase {
  input_status?: 'accepted' | 'applied' | 'unapplied';
  type: 'user_message';
  node_id: string;
  parent_node_id: string | null;
  message_id: string;
  content: string;
  import_files: AttachmentReference[];
  image_refs: AttachmentReference[];
  tool_permission_mode?: 'auto_approve' | 'modify_only' | 'ask_always' | 'plan' | null;
  task_context_mode?: 'attached' | 'detached' | null;
  created_at: number;
}

export interface SidebarNotificationItem extends TranscriptItemBase {
  type: 'sidebar_notification';
  node_id: string;
  message_id: string;
  content: string;
}

export type AssistantProcessBlock =
  | { type: 'reasoning'; id: string; content: string; streaming: boolean }
  | { type: 'content'; id: string; content: string; streaming: boolean }
  | {
      type: 'tool_call';
      id: string;
      tool_call_id: string;
      tool_name: string;
      args_preview: string;
      result_preview: string | null;
      tool_result_id?: string;
      image_refs?: AttachmentReference[];
      status: 'running' | 'complete' | 'error';
    };

export interface AssistantProcessItem extends TranscriptItemBase {
  type: 'assistant_process';
  node_id: string;
  run_id: NullableId;
  status: 'running' | 'complete' | 'stopped' | 'error';
  duration_ms: number | null;
  blocks: AssistantProcessBlock[];
  message?: string | null;
}

export interface AssistantAnswerItem extends TranscriptItemBase {
  type: 'assistant_answer';
  node_id: string;
  message_id: string;
  content: string;
  status: 'complete' | 'stopped' | 'error';
  finish_reason?: string | null;
  created_at: number | null;
}

export interface PlanQuestionOption {
  label?: string | null;
  description?: string | null;
}

export interface PlanQuestionEntry {
  question: string;
  options: PlanQuestionOption[];
}

export interface PlanQuestionItem extends TranscriptItemBase {
  type: 'plan_question';
  node_id: string;
  run_id: NullableId;
  plan_id: string;
  tool_call_id: string;
  status: 'awaiting_answer' | 'answered';
  questions: PlanQuestionEntry[];
  answers: string[] | null;
}

export interface PlanApprovalItem extends TranscriptItemBase {
  type: 'plan_approval';
  node_id: string;
  run_id: NullableId;
  plan_id: string;
  tool_call_id: string;
  status: 'awaiting_approval' | 'approved' | 'rejected' | 'cancelled' | 'superseded';
  plan: string;
  feedback: string | null;
}

export interface ToolApprovalItem extends TranscriptItemBase {
  type: 'tool_approval';
  node_id: string;
  run_id: NullableId;
  tool_call_id: string;
  tool_name: string;
  status: 'awaiting_approval' | 'approved' | 'rejected';
  args_preview: string;
  result_preview: string | null;
}

export interface TaskNotificationItem extends TranscriptItemBase {
  type: 'task_notification';
  node_id: NullableId;
  notification_id: string;
  source_run_id: string;
  source_run_kind: string;
  status: 'unbound' | 'bound' | 'delivering' | 'delivered' | 'delivery_failed' | 'delivery_cancelled';
  summary: string;
  content: string;
  delivery_run_id: NullableId;
}

export interface CompactItem extends TranscriptItemBase {
  type: 'compact';
  node_id: string;
  summary_message_id: NullableId;
  content: string;
  trigger: 'manual' | 'auto';
  pre_tokens: number | null;
  messages_to_keep: number | null;
  created_at: number;
}

export interface RunStatusItem extends TranscriptItemBase {
  type: 'run_status';
  node_id: string;
  run_id: NullableId;
  status: 'running' | 'stopping' | 'stopped' | 'error' | 'reconnecting';
  message?: string | null;
  usage?: UsageInfo;
  generation_rate?: GenerationRate;
  provider_status?: {
    phase: 'waiting' | 'retry_wait' | 'retrying' | 'active' | 'error';
    started_at: number;
    retry_count: number;
    error_code: string | null;
  };
}

export interface PruneSummaryItem extends TranscriptItemBase {
  type: 'prune_summary';
  node_id: string;
  run_id: string;
  message_id: string;
  content: string;
  created_at: number;
  covered_node_ids: string[];
  covered_direct_child_ids: string[];
  coverage_notes: string[];
}

export type TranscriptItem =
  | UserMessageItem
  | SidebarNotificationItem
  | AssistantProcessItem
  | AssistantAnswerItem
  | PlanQuestionItem
  | PlanApprovalItem
  | ToolApprovalItem
  | TaskNotificationItem
  | CompactItem
  | PruneSummaryItem
  | RunStatusItem;

export type TranscriptPatchOperation =
  // 下标相对于增量所属节点（运行视图则相对于该运行），不包含祖先历史。
  | { op: 'upsert'; item: TranscriptItem; index: number }
  | { op: 'remove'; id: string }
  | { op: 'append_text'; id: string; block_id: string; text: string };

export interface TranscriptSnapshot {
  conversation_id: string;
  node_id: string | null;
  revision: number;
  // null 表示该运行已完成，快照包含它的最终内容。
  run_revisions: Record<string, number | null>;
  items: TranscriptItem[];
}

export interface TranscriptPage extends TranscriptSnapshot {
  node_ids: string[];
  branch_node_ids: string[];
  next_cursor: string | null;
}

export interface TranscriptPatch {
  type: 'transcript_patch';
  conversation_id: string;
  node_id: string | null;
  run_id: string | null;
  revision: number;
  base_revision: number | null;
  reset: boolean;
  terminal: boolean;
  operations: TranscriptPatchOperation[];
}

export type TranscriptPlanActionHandler = (item: PlanApprovalItem) => void | Promise<void>;
export type TranscriptPlanRejectHandler = (item: PlanApprovalItem, feedback: string) => void | Promise<void>;
export type TranscriptPlanQuestionAnswerHandler = (item: PlanQuestionItem, answers: string[]) => void | Promise<void>;
export type TranscriptToolApprovalActionHandler = (item: ToolApprovalItem) => void | Promise<void>;
export type TranscriptCopyHandler = (item: TranscriptItem, text: string) => void | Promise<void>;
export type TranscriptUserMessageActionHandler = (item: UserMessageItem, text: string) => void | Promise<void>;
export type TranscriptUserMessageDeleteHandler = (item: UserMessageItem) => void | Promise<void>;

export interface TranscriptActionHandlers {
  onApprovePlan?: TranscriptPlanActionHandler;
  onRejectPlan?: TranscriptPlanRejectHandler;
  onAnswerPlanQuestion?: TranscriptPlanQuestionAnswerHandler;
  onApproveTool?: TranscriptToolApprovalActionHandler;
  onRejectTool?: TranscriptToolApprovalActionHandler;
  onCopyItem?: TranscriptCopyHandler;
  onEditUserMessage?: TranscriptUserMessageActionHandler;
  onDeleteUserMessage?: TranscriptUserMessageDeleteHandler;
  onRetry?: (item: AssistantAnswerItem | RunStatusItem) => void | Promise<void>;
  onEditBranchAnswer?: (item: AssistantAnswerItem) => void | Promise<void>;
  planActionPending?: string | null;
  planErrorByItem?: Record<string, string>;
  toolApprovalPending?: string | null;
  toolApprovalErrorByItem?: Record<string, string>;
}
