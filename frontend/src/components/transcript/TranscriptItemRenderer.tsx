import { memo, useEffect, useState } from 'react';
import { AlertCircle, ChevronRight, Loader2, RotateCw, Scissors, Square } from 'lucide-react';
import type { RunStatusItem, TranscriptActionHandlers, TranscriptItem } from '../../types/transcript';
import { useConversationStore } from '../../store/conversationStore';
import { AssistantAnswerItem } from './items/AssistantAnswerItem';
import { AssistantProcessItem } from './items/AssistantProcessItem';
import { PlanApprovalCard } from './items/PlanApprovalCard';
import { PlanQuestionCard } from './items/PlanQuestionCard';
import { TaskNotificationCard } from './items/TaskNotificationCard';
import { ToolApprovalCard } from './items/ToolApprovalCard';
import { UserMessageItem } from './items/UserMessageItem';
import MarkdownContent from '../MarkdownContent';
import { formatClockTime } from '../../utils/time';

interface TranscriptItemRendererProps extends TranscriptActionHandlers {
  item: TranscriptItem;
  expanded: boolean;
  onExpandedChange: (expanded: boolean) => void;
  drafts: string[];
  onDraftsChange: (drafts: string[]) => void;
}

function UnknownTranscriptItem({ item }: { item: TranscriptItem }) {
  return (
    <div className="transcript-unknown-item w-full flex flex-col items-start" role="listitem">
      <div
        className="flex max-w-[760px] min-w-0 items-start gap-2 rounded-md px-2.5 py-1.5 text-xs"
        style={{
          border: '0.5px solid var(--border)',
          background: 'var(--bg-button-tertiary-hover)',
          color: 'var(--fg-tertiary)',
        }}
      >
        <AlertCircle className="h-3.5 w-3.5 shrink-0" style={{ color: 'var(--icon-accent)' }} />
        <span className="min-w-0 truncate">无法显示的 transcript 项：{item.type || 'unknown'}</span>
      </div>
    </div>
  );
}

function RunStatusTranscriptItem({ item, onRetry }: { item: RunStatusItem; onRetry?: TranscriptActionHandlers['onRetry'] }) {
  const provider = item.provider_status;
  const waiting = item.status === 'running' && (provider?.phase === 'waiting' || provider?.phase === 'retry_wait');
  const canRetry = useConversationStore((state) => {
    const node = state.treeData?.nodes.find((entry) => entry.id === item.node_id);
    return Boolean(item.run_id && node?.parent_id && node.user_content);
  });
  const [now, setNow] = useState(Date.now);
  useEffect(() => {
    if (!waiting) return;
    const timer = window.setInterval(() => setNow(Date.now()), 1000);
    return () => window.clearInterval(timer);
  }, [waiting]);
  // 普通流不重复显示“运行中”；操作进度有明确文案时与终态共用此处。
  if ((item.status === 'running' || item.status === 'reconnecting') && !item.message && !waiting) return null;
  const label = item.status === 'stopping' ? '正在停止' : item.status === 'stopped' ? '已停止' : '出错';
  const busy = item.status === 'running' || item.status === 'reconnecting' || item.status === 'stopping';
  const Icon = busy ? Loader2 : item.status === 'error' ? AlertCircle : Square;
  const message = waiting ? provider.phase === 'retry_wait' ? '等待重试' : '供应商无响应' : item.message || label;
  const retryLabel = item.status === 'stopped' ? '继续' : '重试';
  return (
    <div className="transcript-run-status w-full flex flex-col items-start" role="listitem">
      <div
        className="flex max-w-[760px] min-w-0 items-center gap-2 rounded-md px-2.5 py-1.5 text-xs"
        style={{
          border: '0.5px solid var(--border)',
          background: 'var(--bg-button-secondary)',
          color: item.status === 'error' ? 'var(--destructive)' : 'var(--fg-tertiary)',
        }}
      >
        <Icon className={`h-3.5 w-3.5 shrink-0 ${busy ? 'animate-spin' : ''}`} />
        <span className="min-w-0 whitespace-pre-wrap break-words">
          {message}
          {waiting && ` · 已等待 ${Math.max(0, Math.floor((now - provider.started_at * 1000) / 1000))} 秒`}
          {provider?.error_code && ` · 错误码 ${provider.error_code}`}
          {provider && ` · 已重试 ${provider.retry_count} 次`}
        </span>
        {(item.status === 'error' || item.status === 'stopped') && canRetry && onRetry && (
          <button type="button" className="msg-action-btn shrink-0" onClick={() => void onRetry(item)} aria-label={retryLabel}>
            <RotateCw />{retryLabel}
          </button>
        )}
      </div>
    </div>
  );
}

export const TranscriptItemRenderer = memo(
  function TranscriptItemRenderer({
    item,
    expanded,
    onExpandedChange,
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
    drafts,
    onDraftsChange,
  }: TranscriptItemRendererProps) {
  switch (item.type) {
    case 'user_message':
    case 'sidebar_notification':
      return (
        <UserMessageItem
          item={item}
          expanded={expanded}
          onExpandedChange={onExpandedChange}
          onCopy={onCopyItem}
          onEdit={onEditUserMessage}
          onDelete={onDeleteUserMessage}
        />
      );
    case 'assistant_answer':
      return (
        <AssistantAnswerItem
          item={item}
          onCopy={onCopyItem}
          onRetry={onRetry}
          onEditBranch={onEditBranchAnswer}
        />
      );
    case 'assistant_process':
      return (
        <AssistantProcessItem item={item} />
      );
    case 'plan_question':
      return (
        <PlanQuestionCard
          item={item}
          drafts={drafts}
          onDraftsChange={onDraftsChange}
          onAnswerPlanQuestion={onAnswerPlanQuestion}
          planActionPending={planActionPending}
          planErrorByItem={planErrorByItem}
        />
      );
    case 'plan_approval':
      return (
        <PlanApprovalCard
          item={item}
          feedbackDraft={drafts[0]}
          onFeedbackDraftChange={(value) => onDraftsChange([value])}
          expanded={expanded}
          onExpandedChange={onExpandedChange}
          onApprovePlan={onApprovePlan}
          onRejectPlan={onRejectPlan}
          planActionPending={planActionPending}
          planErrorByItem={planErrorByItem}
        />
      );
    case 'tool_approval':
      return (
        <ToolApprovalCard
          item={item}
          onApproveTool={onApproveTool}
          onRejectTool={onRejectTool}
          toolApprovalPending={toolApprovalPending}
          toolApprovalErrorByItem={toolApprovalErrorByItem}
        />
      );
    case 'task_notification':
      return <TaskNotificationCard item={item} />;
    case 'compact':
    case 'prune_summary':
      return (
        <div className={`${item.type === 'compact' ? 'transcript-compact' : 'transcript-prune-summary'} w-full py-3`} role="listitem">
          <details open={expanded} onToggle={(event) => onExpandedChange(event.currentTarget.open)}
            className="group/summary min-w-0 border-y py-2" style={{ borderColor: 'var(--border)' }}>
            <summary className="flex cursor-pointer list-none items-center gap-2 text-xs" style={{ color: 'var(--fg-tertiary)' }}>
              <Scissors className="h-3.5 w-3.5 shrink-0" />
              <span>{item.type === 'compact' ? `上下文已${item.trigger === 'auto' ? '自动' : '手动'}压缩` : '从此处引入剪枝摘要'}</span>
              <time>{formatClockTime(item.created_at)}</time>
              <ChevronRight className="h-3.5 w-3.5 transition-transform group-open/summary:rotate-90" />
            </summary>
            {expanded && <div className="mt-3 min-w-0 text-sm" style={{ color: 'var(--fg-secondary)' }}>
              {item.type === 'prune_summary' && (
                <p className="mb-2 break-all text-xs" style={{ color: 'var(--fg-tertiary)' }}>
                  来源节点：{item.node_id} · 覆盖 {item.covered_direct_child_ids.length} 个子分支、{item.covered_node_ids.length} 个节点
                </p>
              )}
              <MarkdownContent>{item.content}</MarkdownContent>
              {item.type === 'prune_summary' && item.coverage_notes.length > 0 && (
                <ul className="mt-2 list-disc pl-4 text-xs" style={{ color: 'var(--fg-tertiary)' }}>
                  {item.coverage_notes.map((note, index) => <li key={index}>{note}</li>)}
                </ul>
              )}
            </div>}
          </details>
        </div>
      );
    case 'run_status':
      return <RunStatusTranscriptItem item={item} onRetry={onRetry} />;
    default:
      return <UnknownTranscriptItem item={item} />;
  }
  },
  (prevProps, nextProps) => {
    // 行组件按 item 内容跳过重渲染：未变化的历史消息不再重建 Markdown/折叠等 DOM
    return prevProps.item === nextProps.item
      && prevProps.expanded === nextProps.expanded
      && prevProps.drafts === nextProps.drafts
      && prevProps.planActionPending === nextProps.planActionPending
      && prevProps.planErrorByItem === nextProps.planErrorByItem
      && prevProps.toolApprovalPending === nextProps.toolApprovalPending
      && prevProps.toolApprovalErrorByItem === nextProps.toolApprovalErrorByItem;
  },
);
