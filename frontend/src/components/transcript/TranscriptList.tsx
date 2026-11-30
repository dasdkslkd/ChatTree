import { Fragment, useCallback, useEffect, useImperativeHandle, useMemo, useRef, useState, type ReactNode, type Ref } from 'react';
import { Virtuoso, type VirtuosoHandle } from 'react-virtuoso';
import { ChevronRight, Loader2 } from 'lucide-react';
import { cn } from '@/lib/utils';
import MarkdownContent from '../MarkdownContent';
import type { TranscriptActionHandlers, TranscriptItem } from '../../types/transcript';
import { formatProcessedDuration } from '../../utils/time';
import { TranscriptItemRenderer } from './TranscriptItemRenderer';
import { timelineFromBlocks } from './items/AssistantProcessItem';
import { renderTimelineBlock, type ProcessRenderBlock, type ToolRenderItem } from './items/AssistantProcessTimeline';
import { ToolCallCard } from './items/ToolCallRenderer';

const PROCESS_ITEM_TYPES = new Set<TranscriptItem['type']>([
  'assistant_process',
  'plan_question',
  'plan_approval',
  'tool_approval',
  'task_notification',
]);

function PendingUserMessage({ content }: { content: string }) {
  return (
    <div className="w-full flex flex-col group items-end" role="listitem">
      <div className="flex flex-col max-w-full min-w-0 items-end">
        <div
          className="max-w-full min-w-0 break-words px-3 py-2 rounded-2xl rounded-br-sm leading-relaxed prose prose-sm prose-invert [&_p]:m-0 [&_p:not(:last-child)]:mb-2"
          style={{
            background: 'linear-gradient(160deg, color-mix(in srgb, var(--accent-soft) 45%, transparent), color-mix(in srgb, var(--accent-soft) 25%, transparent))',
            border: '0.5px solid color-mix(in srgb, var(--icon-accent) 28%, transparent)',
            boxShadow: 'var(--highlight-top)',
            color: 'var(--fg-85)',
            fontSize: 'var(--codex-chat-font-size)',
            lineHeight: 'calc(var(--codex-chat-font-size) + 9px)',
          }}
        >
          <MarkdownContent enableMermaid>{content}</MarkdownContent>
        </div>
        <span
          className="mt-1 flex items-center gap-1 self-end text-[11px]"
          style={{ color: 'var(--fg-tertiary)' }}
          role="status"
        >
          <Loader2 className="h-3 w-3 animate-spin" />
          发送中
        </span>
      </div>
    </div>
  );
}

export interface TranscriptScrollAnchor {
  id: string;
  nodeId: string | null;
  offset: number;
}

export interface TranscriptListHandle {
  getAnchor: () => TranscriptScrollAnchor | null;
  scrollToAnchor: (anchor: TranscriptScrollAnchor) => boolean;
  scrollToNode: (nodeId: string) => boolean;
  scrollToBottom: () => void;
}

interface TranscriptListProps extends TranscriptActionHandlers {
  ref?: Ref<TranscriptListHandle>;
  scrollParent?: HTMLElement;
  followOutput?: () => boolean;
  bottomPadding?: number;

  items: TranscriptItem[];
  isLoading?: boolean;
  transcriptError?: string | null;
  pendingUserItems?: Array<{ id: string; runId: string; content: string }>;
  renderItem?: (item: TranscriptItem, defaultItem: ReactNode) => ReactNode;
}

function ProcessedItemsFold({
  items,
  totalDuration,
  expanded,
  onToggle,
}: {
  items: TranscriptItem[];
  totalDuration: number;
  expanded: boolean;
  onToggle: () => void;
}) {
  const streaming = items.some((item) => (item as { status?: string }).status === 'running');
  const [durationMs, setDurationMs] = useState(totalDuration);
  useEffect(() => {
    if (!streaming) return;
    const baseAt = Date.now() - totalDuration;
    const timer = window.setInterval(() => {
      setDurationMs(Math.max(totalDuration, Date.now() - baseAt));
    }, 1000);
    return () => window.clearInterval(timer);
  }, [streaming, totalDuration]);
  const duration = streaming ? durationMs : totalDuration;
  return (
    <div className="w-full flex flex-col items-start" role="listitem">
      <div className={cn('processed-fold', expanded && 'expanded')}>
        <button
          type="button"
          className="processed-fold-button"
          aria-expanded={expanded}
          onClick={onToggle}
        >
          <span>{duration > 0 ? `已处理 ${formatProcessedDuration(duration) ?? ''}`.trim() : '已处理'}</span>
          <ChevronRight className="processed-fold-chevron" />
        </button>
      </div>
    </div>
  );
}

type CanonicalTranscriptGroup =
  | { kind: 'single'; item: TranscriptItem }
  | { kind: 'process'; items: TranscriptItem[]; duration: number };

type TranscriptGroup = CanonicalTranscriptGroup
  | { kind: 'pending'; id: string; runId: string; content: string };

function groupTranscriptItems(
  items: TranscriptItem[],
  pendingUserItems: Array<{ id: string; runId: string; content: string }>,
): TranscriptGroup[] {
  const groups: CanonicalTranscriptGroup[] = [];
  let pending: TranscriptItem[] = [];
  const flush = () => {
    if (pending.length === 0) return;
    const duration = pending.reduce((duration, item) => {
      const value = (item as { duration_ms?: number | null }).duration_ms;
      return Math.max(duration, typeof value === 'number' ? value : 0);
    }, 0);
    groups.push({ kind: 'process', items: pending, duration });
    pending = [];
  };
  const itemRunId = (item: TranscriptItem) => item.type === 'task_notification'
    ? item.delivery_run_id : 'run_id' in item ? item.run_id : null;
  for (const item of items) {
    // 压缩、引导和侧边通知都属于原节点，不打断已有过程分组。
    if ((item.type === 'compact' || item.type === 'sidebar_notification' || (item.type === 'user_message' && item.input_status))
      && pending.length > 0 && item.node_id === pending[0].node_id) {
      pending.push(item);
      continue;
    }
    const isProcess = PROCESS_ITEM_TYPES.has(item.type);
    if (isProcess && (pending.length === 0 || (
      item.node_id === pending[0].node_id && itemRunId(item) === itemRunId(pending[0])
    ))) {
      pending.push(item);              // 过程类且与组首同 run/node → 并入当前组
    } else {
      flush();                         // 否则结算当前组
      if (isProcess) pending.push(item);   // 过程类 → 用它开新组
      else groups.push({ kind: 'single', item });  // 非过程类 → 单独输出
    }
  }
  flush();
  const pendingByRunId = new Map(pendingUserItems.map((item) => [item.runId, item]));
  const ordered: TranscriptGroup[] = [];
  for (const group of groups) {
    const item = group.kind === 'single' ? group.item : group.items[0];
    const runId = item ? itemRunId(item) : null;
    const pending = runId ? pendingByRunId.get(runId) : undefined;
    if (runId && pending) {
      ordered.push({ kind: 'pending', ...pending });
      pendingByRunId.delete(runId);
    }
    ordered.push(group);
  }
  ordered.push(...Array.from(
    pendingByRunId.values(),
    (item) => ({ kind: 'pending' as const, ...item }),
  ));
  return ordered;
}

type TranscriptRow = { key: string; nodeId: string | null } & (
  | { kind: 'item'; item: TranscriptItem }
  | { kind: 'pending'; content: string }
  | { kind: 'fold'; group: Extract<TranscriptGroup, { kind: 'process' }>; stateKey: string; expanded: boolean }
  | { kind: 'block'; block: ProcessRenderBlock; isTail: boolean }
  | { kind: 'tools'; count: number; expanded: boolean }
  | { kind: 'tool'; tool: ToolRenderItem; groupPosition?: 'middle' | 'last' }
);

function transcriptRows(groups: TranscriptGroup[], expanded: Record<string, boolean>): TranscriptRow[] {
  const rows: TranscriptRow[] = [];
  for (const group of groups) {
    if (group.kind === 'pending') {
      rows.push({ kind: 'pending', key: group.id, nodeId: null, content: group.content });
      continue;
    }
    if (group.kind === 'single') {
      rows.push({ kind: 'item', key: group.item.id, nodeId: group.item.node_id, item: group.item });
      continue;
    }
    const nodeId = group.items[0].node_id;
    const key = `fold:${group.items[0].id}`;
    const streaming = group.items.some((item) => 'status' in item && item.status === 'running');
    const stateKey = `${key}:${streaming}`;
    const open = expanded[stateKey] ?? streaming;
    rows.push({ kind: 'fold', key, nodeId, group, stateKey, expanded: open });
    if (!open) continue;
    for (const item of group.items) {
      if (item.type !== 'assistant_process') {
        rows.push({ kind: 'item', key: item.id, nodeId, item });
        continue;
      }
      const timeline = timelineFromBlocks(item);
      if (timeline.length === 0 && item.status === 'running') {
        rows.push({ kind: 'item', key: item.id, nodeId, item });
      }
      timeline.forEach((block, index) => {
        const blockKey = `${item.id}:${block.key}`;
        if (block.type !== 'tools') {
          rows.push({ kind: 'block', key: blockKey, nodeId, block, isTail: index === timeline.length - 1 });
          return;
        }
        if (block.items.length > 1) {
          const toolsOpen = expanded[blockKey] ?? true;
          rows.push({ kind: 'tools', key: blockKey, nodeId, count: block.items.length, expanded: toolsOpen });
          if (!toolsOpen) return;
        }
        for (const [index, tool] of block.items.entries()) {
          rows.push({ kind: 'tool', key: `${item.id}:tool:${tool.key}`, nodeId, tool,
            groupPosition: block.items.length > 1 ? (index === block.items.length - 1 ? 'last' : 'middle') : undefined });
        }
      });
    }
  }
  return rows;
}

const EMPTY_DRAFTS: string[] = [];
const EMPTY_PENDING: Array<{ id: string; runId: string; content: string }> = [];

function TranscriptFooter({ context }: { context?: { bottomPadding: number } }) {
  return <div style={{ height: context?.bottomPadding ?? 0 }} />;
}

export function TranscriptList({
  ref,
  scrollParent,
  followOutput,
  bottomPadding = 0,
  items,
  isLoading = false,
  transcriptError = null,
  pendingUserItems = EMPTY_PENDING,
  onApprovePlan,
  onRejectPlan,
  onAnswerPlanQuestion,
  onApproveTool,
  onRejectTool,
  onCopyItem,
  onEditUserMessage,
  onDeleteUserMessage,
  onRetry,
  onEditBranchAnswer,
  planActionPending,
  planErrorByItem,
  toolApprovalPending,
  toolApprovalErrorByItem,
  renderItem,
}: TranscriptListProps) {
  // 数据契约：MainPage 入口（onSnapshot / applyTranscriptPatch）已逐 item 归一化（幂等），此处直接消费
  const groups = useMemo(
    () => groupTranscriptItems(items, pendingUserItems),
    [items, pendingUserItems],
  );
  const virtuoso = useRef<VirtuosoHandle>(null);
  const [expanded, setExpanded] = useState<Record<string, boolean>>({});
  const [participationDrafts, setParticipationDrafts] = useState<Record<string, string[]>>({});
  const rows = useMemo(() => transcriptRows(groups, expanded), [groups, expanded]);
  const changeExpanded = (key: string, value: boolean) => setExpanded((state) => ({ ...state, [key]: value }));
  const scrollToBottom = useCallback(() => {
    virtuoso.current?.scrollToIndex({ index: 'LAST', align: 'end' });
  }, []);
  useImperativeHandle(ref, () => ({
    getAnchor: () => {
      if (!scrollParent) return null;
      const top = scrollParent.getBoundingClientRect().top;
      const elements = scrollParent.querySelectorAll<HTMLElement>('[data-history-row-id]');
      const element = Array.from(elements).find((entry) => entry.getBoundingClientRect().bottom > top);
      if (!element) return null;
      return { id: element.dataset.historyRowId!, nodeId: element.dataset.historyNodeId || null,
        offset: top - element.getBoundingClientRect().top };
    },
    scrollToAnchor: (anchor) => {
      const index = rows.findIndex((row) => row.key === anchor.id);
      if (index < 0) return false;
      virtuoso.current?.scrollToIndex({ index, align: 'start', offset: anchor.offset });
      return true;
    },
    scrollToNode: (nodeId) => {
      const index = rows.findIndex((row) => row.nodeId === nodeId);
      if (index < 0) return false;
      virtuoso.current?.scrollToIndex({ index, align: 'start' });
      return true;
    },
    scrollToBottom,
  }), [rows, scrollParent, scrollToBottom]);
  const renderDefault = useCallback(
    (item: TranscriptItem) => (
      <TranscriptItemRenderer
        item={item}
        expanded={expanded[item.id] ?? (item.type === 'plan_approval' && item.status === 'awaiting_approval')}
        onExpandedChange={(value) => setExpanded((state) => ({ ...state, [item.id]: value }))}
        drafts={participationDrafts[item.id] ?? (
          item.type === 'plan_question' ? item.questions.map(() => '') : item.type === 'plan_approval' ? [''] : EMPTY_DRAFTS
        )}
        onDraftsChange={(drafts) => setParticipationDrafts((state) => ({ ...state, [item.id]: drafts }))}
        onApprovePlan={onApprovePlan}
        onRejectPlan={onRejectPlan}
        onAnswerPlanQuestion={onAnswerPlanQuestion}
        onApproveTool={onApproveTool}
        onRejectTool={onRejectTool}
        onCopyItem={onCopyItem}
        onEditUserMessage={onEditUserMessage}
        onDeleteUserMessage={onDeleteUserMessage}
        onRetry={onRetry}
        onEditBranchAnswer={onEditBranchAnswer}
        planActionPending={planActionPending}
        planErrorByItem={planErrorByItem}
        toolApprovalPending={toolApprovalPending}
        toolApprovalErrorByItem={toolApprovalErrorByItem}
      />
    ),
    [expanded, participationDrafts, onApprovePlan, onRejectPlan, onAnswerPlanQuestion, onApproveTool, onRejectTool, onCopyItem, onEditUserMessage, onDeleteUserMessage, onRetry, onEditBranchAnswer, planActionPending, planErrorByItem, toolApprovalPending, toolApprovalErrorByItem],
  );

  if (items.length === 0 && pendingUserItems.length === 0) {
    return (
      <div className="transcript-list flex w-full flex-col" role="list">
        {transcriptError && (
          <div className="transcript-error py-4 text-center text-sm" style={{ color: 'var(--destructive)' }} role="status">
            {transcriptError}
          </div>
        )}
        <div className="transcript-empty py-8 text-center text-sm" style={{ color: 'var(--fg-tertiary)' }} role="listitem">
          {isLoading ? '正在加载对话...' : '暂无对话内容'}
        </div>
      </div>
    );
  }

  const renderRow = (_index: number, row: TranscriptRow) => {
    let content: ReactNode;
    switch (row.kind) {
      case 'pending': content = <PendingUserMessage content={row.content} />; break;
      case 'item': {
        const defaultItem = renderDefault(row.item);
        content = renderItem ? renderItem(row.item, defaultItem) : defaultItem;
        break;
      }
      case 'fold': content = <ProcessedItemsFold items={row.group.items} totalDuration={row.group.duration}
        expanded={row.expanded} onToggle={() => changeExpanded(row.stateKey, !row.expanded)} />; break;
      case 'block': {
        const stateKey = `${row.key}:${row.block.type === 'reasoning' && row.block.streaming}`;
        content = renderTimelineBlock(row.block, row.isTail, expanded[stateKey], (value) => changeExpanded(stateKey, value));
        break;
      }
      case 'tools': content = <div className={cn('tool-group', row.expanded ? 'tool-group-start' : 'collapsed')}>
        <button type="button" className="tool-group-header" aria-expanded={row.expanded}
          onClick={() => changeExpanded(row.key, !row.expanded)}>
          <ChevronRight className="tg-chevron" /><span>工具调用</span><span className="tg-count">{row.count} 个</span>
        </button>
      </div>; break;
      case 'tool': content = <ToolCallCard item={row.tool} expanded={expanded[row.key] ?? false}
        onExpandedChange={(value) => changeExpanded(row.key, value)} />; break;
    }
    const groupedTool = row.kind === 'tool' && row.groupPosition;
    return <div className={cn('transcript-row w-full min-w-0', !groupedTool && 'pt-0.5',
      (row.kind !== 'tools' || !row.expanded) && groupedTool !== 'middle' && 'pb-0.5')}
      data-history-row-id={row.key} data-history-node-id={row.nodeId ?? undefined}>
      {groupedTool ? <div className={cn('tool-group tool-group-continuation', groupedTool === 'last' && 'tool-group-end')}>
        {content}
      </div> : content}
    </div>;
  };
  return (
    <div className="transcript-list w-full min-w-0" role="list">
      {transcriptError && <div className="py-2 text-center text-xs" style={{ color: 'var(--destructive)' }} role="status">{transcriptError}</div>}
      {scrollParent ? <Virtuoso
        ref={virtuoso}
        customScrollParent={scrollParent}
        context={{ bottomPadding }}
        components={{ Footer: TranscriptFooter }}
        data={rows}
        computeItemKey={(_index, row) => row.key}
        initialTopMostItemIndex={{ index: rows.length - 1, align: 'end' }}
        totalListHeightChanged={() => {
          if (followOutput?.()) scrollToBottom();
        }}
        increaseViewportBy={{ top: 600, bottom: 600 }}
        itemContent={renderRow}
      /> : rows.map((row, index) => <Fragment key={row.key}>{renderRow(index, row)}</Fragment>)}
    </div>
  );
}
