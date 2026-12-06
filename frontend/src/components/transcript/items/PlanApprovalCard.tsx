import { Check, ChevronRight, ClipboardList, Loader2, X } from 'lucide-react';
import { cn } from '@/lib/utils';
import MarkdownContent from '../../MarkdownContent';
import type { PlanApprovalItem, TranscriptPlanActionHandler, TranscriptPlanRejectHandler } from '../../../types/transcript';

function statusLabel(status: string | null | undefined, pending: string | null): string {
  if (status === 'approved') return '已批准';
  if (status === 'rejected') return '已要求修改';
  if (status === 'cancelled') return '已取消';
  if (status === 'superseded') return '已被替代';
  if (pending === 'approve') return '实现中';
  if (pending === 'reject') return '修改中';
  return '等待批准';
}

export function PlanApprovalCard({
  item,
  feedbackDraft,
  onFeedbackDraftChange,
  expanded,
  onExpandedChange,
  onApprovePlan,
  onRejectPlan,
  planActionPending = null,
  planErrorByItem = {},
}: {
  item: PlanApprovalItem;
  feedbackDraft: string;
  onFeedbackDraftChange: (value: string) => void;
  expanded: boolean;
  onExpandedChange: (expanded: boolean) => void;
  onApprovePlan?: TranscriptPlanActionHandler;
  onRejectPlan?: TranscriptPlanRejectHandler;
  planActionPending?: string | null;
  planErrorByItem?: Record<string, string>;
}) {
  const awaiting = item.status === 'awaiting_approval';
  const label = statusLabel(item.status, planActionPending);
  const title = (item.plan || '').split(/\r?\n/).map((line) => line.trim().replace(/^#+\s*/, '')).find(Boolean) || '计划';

  return (
    <div className="transcript-plan-approval w-full flex flex-col items-start" role="listitem">
      <div className="flex max-w-[760px] w-full min-w-0 flex-col gap-2 text-sm" style={{ color: 'var(--fg-secondary)' }}>
        <div className="flex min-w-0 items-center gap-2 text-xs font-medium" style={{ color: 'var(--fg-tertiary)' }}>
          <ClipboardList className="h-3.5 w-3.5 shrink-0" style={{ color: 'var(--icon-accent)' }} />
          <button
            type="button"
            className="hover-row flex min-w-0 flex-1 items-center gap-2 rounded-md text-left"
            style={{ color: 'inherit' }}
            onClick={() => onExpandedChange(!expanded)}
            aria-expanded={expanded}
          >
            <span className="shrink-0">计划 · {label}</span>
            {!expanded && <span className="min-w-0 truncate font-normal">{title}</span>}
            <ChevronRight className={cn('h-3.5 w-3.5 shrink-0 transition-transform', expanded && 'rotate-90')} />
          </button>
        </div>
        {expanded && item.plan && (
          <div
            className="plan-markdown-panel min-w-0 prose prose-sm max-w-none [&_p]:m-0 [&_p:not(:last-child)]:mb-2"
            style={{
              color: 'var(--fg-secondary)',
              fontSize: 'var(--codex-chat-font-size)',
              lineHeight: 'calc(var(--codex-chat-font-size) + 8px)',
            }}
          >
            <MarkdownContent enableMermaid>{item.plan}</MarkdownContent>
          </div>
        )}
        {item.feedback && (
          <div className="text-xs whitespace-pre-wrap break-words" style={{ color: 'var(--fg-tertiary)' }}>{item.feedback}</div>
        )}
        {awaiting && expanded && (
          <div className="flex flex-col gap-2 pt-1">
            <textarea
              aria-label="计划修改意见"
              value={feedbackDraft}
              onChange={(event) => onFeedbackDraftChange(event.target.value)}
              disabled={planActionPending !== null}
              placeholder="填写需要调整的目标、范围或实现方式…"
              className="min-h-[72px] w-full resize-y rounded-md px-2.5 py-2 text-sm outline-none"
              style={{
                border: '0.5px solid var(--border)',
                background: 'var(--bg-input)',
                color: 'var(--fg-85)',
              }}
            />
            <div className="flex flex-wrap items-center gap-2">
              <button
                type="button"
                className="inline-flex h-7 items-center gap-1 rounded-md border px-2 text-xs transition-colors bg-[var(--bg-button-secondary)] hover:bg-[var(--bg-button-tertiary-hover)] disabled:opacity-50 disabled:cursor-not-allowed"
                style={{
                  borderColor: 'var(--border)',
                  color: 'var(--fg-85)',
                }}
                onClick={() => onApprovePlan?.(item)}
                disabled={planActionPending !== null}
              >
                {planActionPending === 'approve' ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Check className="h-3.5 w-3.5" />}
                接受计划
              </button>
              <button
                type="button"
                className="inline-flex h-7 items-center gap-1 rounded-md border px-2 text-xs transition-colors bg-[var(--bg-button-secondary)] hover:bg-[var(--bg-button-tertiary-hover)] disabled:opacity-50 disabled:cursor-not-allowed"
                style={{
                  borderColor: 'var(--border)',
                  color: 'var(--fg-secondary)',
                }}
                onClick={() => onRejectPlan?.(item, feedbackDraft.trim())}
                disabled={planActionPending !== null || !feedbackDraft.trim()}
              >
                <X className="h-3.5 w-3.5" />
                提交修改意见
              </button>
            </div>
          </div>
        )}
        {planErrorByItem[item.id] && <div className="text-xs" style={{ color: 'var(--destructive)' }}>{planErrorByItem[item.id]}</div>}
      </div>
    </div>
  );
}
