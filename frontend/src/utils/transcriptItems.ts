import type { TranscriptItem, TranscriptPatch, TranscriptSnapshot, UserMessageItem } from '../types/transcript';
import { parseFileMention } from './fileMention';

export interface TranscriptState {
  conversationId: string | null;
  nodeId: string | null;
  revision: number;
  runRevisions: Record<string, number | null>;
  items: TranscriptItem[];
}

export type TranscriptScrollTarget = {
  messageId?: string | null;
  nodeId?: string | null;
};

export function getTranscriptItemNodeId(item: TranscriptItem): string | null {
  return item.node_id || null;
}

export function getTranscriptItemMessageId(item: TranscriptItem): string | null {
  return 'message_id' in item ? item.message_id : null;
}

export function findTranscriptAnchorElement(
  container: HTMLElement | null,
  target: TranscriptScrollTarget,
): HTMLElement | null {
  const anchors = Array.from(
    container?.querySelectorAll<HTMLElement>('[data-transcript-message-id], [data-transcript-node-id]') ?? [],
  );
  if (target.messageId) {
    const byMessage = anchors.find((element) => element.dataset.transcriptMessageId === target.messageId);
    if (byMessage) return byMessage;
  }
  if (target.nodeId) {
    const byNode = anchors.find((element) => element.dataset.transcriptNodeId === target.nodeId);
    if (byNode) return byNode;
  }
  return null;
}

export function isTranscriptItemVisibleNow(
  item: TranscriptItem,
  currentConversationId: string | null,
  selectedBranchTipId: string | null,
): boolean {
  if (!currentConversationId) return false;
  if (item.conversation_id && item.conversation_id !== currentConversationId) return false;
  const itemNodeId = getTranscriptItemNodeId(item);
  return !itemNodeId || itemNodeId === selectedBranchTipId;
}

export function isTranscriptItemOnCurrentBranch(
  item: TranscriptItem,
  currentConversationId: string | null,
  currentBranchNodeIds: Set<string>,
): boolean {
  if (!currentConversationId) return false;
  if (item.conversation_id && item.conversation_id !== currentConversationId) return false;
  const itemNodeId = getTranscriptItemNodeId(item);
  return Boolean(itemNodeId && currentBranchNodeIds.has(itemNodeId));
}

export function getEditableUserMessageAttachmentRefs(
  item: UserMessageItem,
): {
  importFiles: string[];
  imageRefs: Array<{ filename: string; mime_type?: string }>;
} {
  return {
    importFiles: (item.import_files ?? []).map((file) => file.filename).filter(Boolean),
    imageRefs: (item.image_refs ?? [])
      .filter((file) => Boolean(file.filename))
      .map((file) => ({ filename: file.filename, mime_type: file.mime_type ?? undefined })),
  };
}

function getUserImportFileNames(message: UserMessageItem): string[] {
  const structured = (message.import_files ?? [])
    .map((file) => file.filename)
    .filter(Boolean);
  if (structured.length > 0) return structured;
  return parseFileMention(message.content)?.fileNames ?? [];
}

function getUserImageRefs(message: UserMessageItem): Array<{ filename: string; mime_type?: string }> {
  return (message.image_refs ?? [])
    .filter((file) => Boolean(file.filename))
    .map((file) => ({ filename: file.filename, mime_type: file.mime_type ?? undefined }));
}

export function getUserAttachmentNames(message: UserMessageItem): string[] {
  return [
    ...getUserImportFileNames(message),
    ...getUserImageRefs(message).map(file => file.filename),
  ];
}

export type TranscriptPatchResult =
  | { status: 'applied'; state: TranscriptState }
  | { status: 'ignored'; state: TranscriptState }
  | { status: 'snapshot_needed'; state: TranscriptState };

const TRANSCRIPT_ITEM_TYPES = new Set([
  'user_message',
  'assistant_process',
  'assistant_answer',
  'plan_question',
  'plan_approval',
  'tool_approval',
  'task_notification',
  'compact',
  'prune_summary',
  'run_status',
]);

export function normalizeTranscriptItems(items: TranscriptItem[]): TranscriptItem[] {
  return items.filter((item) => (
    typeof item.id === 'string'
    && typeof item.type === 'string'
    && TRANSCRIPT_ITEM_TYPES.has(item.type)
  ));
}

export function stateFromTranscriptSnapshot(snapshot: TranscriptSnapshot): TranscriptState {
  return {
    conversationId: snapshot.conversation_id,
    nodeId: snapshot.node_id,
    revision: Number(snapshot.revision || 0),
    runRevisions: snapshot.run_revisions,
    items: normalizeTranscriptItems(snapshot.items || []),
  };
}

export function applyTranscriptPatch(
  state: TranscriptState,
  patch: TranscriptPatch,
  branchNodeIds?: ReadonlySet<string>,
): TranscriptPatchResult {
  if (state.conversationId !== patch.conversation_id) {
    return { status: 'snapshot_needed', state };
  }

  const isCurrentNode = state.nodeId === patch.node_id;
  if (!isCurrentNode && (!patch.node_id || !branchNodeIds?.has(patch.node_id))) {
    return { status: 'snapshot_needed', state };
  }

  // 游标属于运行事件；两个订阅读取同一事件时必须看到相同游标。
  const revision = patch.run_id ? state.runRevisions[patch.run_id] : undefined;
  if (patch.run_id && (revision === null || (
    !patch.terminal && revision !== undefined && patch.revision <= revision
  ))) {
    return { status: 'ignored', state };
  }

  if (patch.run_id && !patch.reset && (
    typeof revision !== 'number' || patch.base_revision === null || patch.base_revision > revision
  )) {
    return { status: 'snapshot_needed', state };
  }

  let nextItems = patch.reset ? [] : patch.node_id === null
    ? [...state.items]
    : state.items.filter((item) => item.node_id === patch.node_id);
  for (const operation of patch.operations || []) {
    if (operation.op === 'remove') {
      nextItems = nextItems.filter((item) => item.id !== operation.id);
    }
  }
  const upserts: Array<{ item: TranscriptItem; index: number }> = [];
  for (const operation of patch.operations || []) {
    if (operation.op !== 'upsert') {
      continue;
    }
    const item = normalizeTranscriptItems([operation.item])[0];
    const index = Number(operation.index);
    if (!item || !Number.isInteger(index) || index < 0) {
      return { status: 'snapshot_needed', state };
    }
    if (item.type === 'user_message') {
      const previous = state.items.find((existing) => existing.id === item.id);
      if (previous?.type === 'user_message' && previous.parent_node_id !== item.parent_node_id) {
        // 节点重挂后，节点增量不包含新祖先（如压缩摘要）；必须重取完整分支。
        return { status: 'snapshot_needed', state };
      }
    }
    upserts.push({ item, index });
  }
  upserts.sort((left, right) => left.index - right.index);
  // 同索引项按操作顺序顺延，保证先到者（如用户消息）不被后到者插到自己前面
  for (let position = 1; position < upserts.length; position += 1) {
    if (upserts[position].index <= upserts[position - 1].index) {
      upserts[position].index = upserts[position - 1].index + 1;
    }
  }
  const upsertIds = new Set(upserts.map(({ item }) => item.id));
  nextItems = nextItems.filter((item) => !upsertIds.has(item.id));
  for (const { item, index } of upserts) {
    nextItems.splice(Math.min(index, nextItems.length), 0, item);
  }
  for (const operation of patch.operations) {
    if (operation.op !== 'append_text') continue;
    const itemIndex = nextItems.findIndex((item) => item.id === operation.id);
    const item = nextItems[itemIndex];
    if (item?.type !== 'assistant_process') return { status: 'snapshot_needed', state };
    const blockIndex = item.blocks.findIndex((block) => block.id === operation.block_id);
    const block = item.blocks[blockIndex];
    if (!block || block.type === 'tool_call') return { status: 'snapshot_needed', state };
    const blocks = [...item.blocks];
    blocks[blockIndex] = { ...block, content: block.content + operation.text };
    nextItems[itemIndex] = { ...item, blocks };
  }

  if (patch.node_id !== null) {
    const branch = [...(branchNodeIds ?? [])];
    const descendants = new Set(branch.slice(0, branch.indexOf(patch.node_id)));
    const otherItems = state.items.filter((item) => item.node_id !== patch.node_id);
    const nextNodeIndex = otherItems.findIndex((item) => item.node_id && descendants.has(item.node_id));
    const insertAt = nextNodeIndex < 0 ? otherItems.length : nextNodeIndex;
    nextItems = [...otherItems.slice(0, insertAt), ...nextItems, ...otherItems.slice(insertAt)];
  }

  return {
    status: 'applied',
    state: {
      ...state,
      revision: isCurrentNode ? patch.revision : state.revision,
      runRevisions: patch.run_id ? { ...state.runRevisions, [patch.run_id]: patch.terminal ? null : patch.revision } : state.runRevisions,
      items: nextItems,
    },
  };
}
