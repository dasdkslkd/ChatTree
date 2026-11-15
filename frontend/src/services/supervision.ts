import { executionApi } from '../api/execution';
import { messageApi } from '../api/message';
import { createQueuedMessageId } from '../utils/identifiers';
import type { Conversation } from '../types/conversation';
import type { SendMessageRequest } from '../types/message';

/** 两个输入框都排队到固定监督者，不把其运行编号冒充执行者运行。 */
export async function sendToSupervisor(sidebar: Conversation, request: Pick<SendMessageRequest, 'content' | 'import_files' | 'image_refs'>) {
  const active = await messageApi.getActiveStreams(sidebar.id);
  return executionApi.enqueue(sidebar.id, createQueuedMessageId(), {
    ...request,
    parent_node_id: sidebar.current_node_id,
    provider_id: sidebar.provider_id,
    model_id: sidebar.model_id,
    reasoning_effort: sidebar.reasoning_effort,
    thinking_enabled: sidebar.thinking_enabled,
    tool_permission_mode: 'full_allow',
    task_context_mode: 'detached',
  }, active.filter(run => run.kind === 'chat' && !run.done).map(run => run.run_id));
}
