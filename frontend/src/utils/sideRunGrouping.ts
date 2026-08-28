import type { StreamState } from '../services/streamManager';
import type { RunTimelineProjection } from '../types/run';
import { getSlashRunLabel } from './slashRuntime';

export const SIDE_RUN_GROUP_ORDER = ['side_question', 'subagent', 'command', 'workflow', 'direct_response'] as const;

export type SideRunGroupKind = typeof SIDE_RUN_GROUP_ORDER[number];

export interface SideRunLike {
  runId: string;
  kind: string;
  status?: string;
  createdAt: number;
  createdByRunId?: string | null;
  summary?: string;
  metadata?: Record<string, unknown>;
  timeline?: RunTimelineProjection | null;
}

export interface SideRunDraftLike {
  run: SideRunLike;
}

export interface SideRunGroupItem<TDraft extends SideRunDraftLike> {
  draft: TDraft;
  run: TDraft['run'];
  steps: TDraft[];
}

export interface SideRunGroup<TDraft extends SideRunDraftLike> {
  kind: SideRunGroupKind;
  runs: Array<SideRunGroupItem<TDraft>>;
}

export interface WorkflowProgressStep {
  key: string;
  label: string;
  status: 'running' | 'completed' | 'error' | 'stopped' | 'pending';
  eventIndex: number;
  childRunId: string | null;
}

function isTopLevelSideRunKind(kind: string): kind is SideRunGroupKind {
  return (SIDE_RUN_GROUP_ORDER as readonly string[]).includes(kind);
}

function metadataNumber(metadata: Record<string, unknown> | undefined, keys: string[]): number | null {
  for (const key of keys) {
    const value = metadata?.[key];
    if (typeof value === 'number' && Number.isFinite(value)) return value;
    if (typeof value === 'string' && value.trim() !== '') {
      const parsed = Number(value);
      if (Number.isFinite(parsed)) return parsed;
    }
  }
  return null;
}

export function getWorkflowStepOrder(run: SideRunLike): number {
  return metadataNumber(run.metadata, [
    'workflow_step_index',
    'step_index',
    'step_order',
    'order',
    'index',
  ]) ?? Number.MAX_SAFE_INTEGER;
}

function compareByCreatedAtDesc<TDraft extends SideRunDraftLike>(a: TDraft, b: TDraft): number {
  return (b.run.createdAt || 0) - (a.run.createdAt || 0);
}

function compareWorkflowSteps<TDraft extends SideRunDraftLike>(a: TDraft, b: TDraft): number {
  const orderDelta = getWorkflowStepOrder(a.run) - getWorkflowStepOrder(b.run);
  if (orderDelta !== 0) return orderDelta;
  return (a.run.createdAt || 0) - (b.run.createdAt || 0);
}

function isWorkflowChildRun<TDraft extends SideRunDraftLike>(draft: TDraft, workflowRunIds: Set<string>): boolean {
  if (draft.run.kind === 'workflow_step') return Boolean(draft.run.createdByRunId);
  return Boolean(draft.run.createdByRunId && workflowRunIds.has(draft.run.createdByRunId));
}

export function groupDetachedSideRuns<TDraft extends SideRunDraftLike>(drafts: TDraft[]): Array<SideRunGroup<TDraft>> {
  const workflowRunIds = new Set(drafts
    .filter((draft) => draft.run.kind === 'workflow')
    .map((draft) => draft.run.runId));
  const stepsByParent = new Map<string, TDraft[]>();
  for (const draft of drafts) {
    const createdByRunId = draft.run.createdByRunId;
    if (!createdByRunId) continue;
    if (!isWorkflowChildRun(draft, workflowRunIds)) continue;
    const steps = stepsByParent.get(createdByRunId) ?? [];
    steps.push(draft);
    stepsByParent.set(createdByRunId, steps);
  }

  return SIDE_RUN_GROUP_ORDER
    .map((kind) => {
      const runs = drafts
        .filter((draft) => !isWorkflowChildRun(draft, workflowRunIds) && draft.run.kind === kind && isTopLevelSideRunKind(draft.run.kind))
        .sort(compareByCreatedAtDesc)
        .map((draft) => ({
          draft,
          run: draft.run,
          steps: [...(stepsByParent.get(draft.run.runId) ?? [])].sort(compareWorkflowSteps),
        }));
      return { kind, runs };
    })
    .filter((group) => group.runs.length > 0);
}

export function getWorkflowProgressSteps(run: SideRunLike): WorkflowProgressStep[] {
  const phases = new Map<string, WorkflowProgressStep>();
  for (const [eventIndex, phase] of (run.timeline?.workflow_phases || []).entries()) {
    const existing = phases.get(phase.name);
    phases.set(phase.name, {
      key: `phase:${phase.name}`,
      label: phase.name,
      status: phase.state === 'finished'
        ? 'completed'
        : existing?.status === 'completed'
          ? 'completed'
          : 'running',
      eventIndex: existing?.eventIndex ?? eventIndex,
      childRunId: null,
    });
  }
  const allSteps = [...phases.values()].sort((a, b) => a.eventIndex - b.eventIndex);
  if (allSteps.length === 0 && run.timeline?.run_result) {
    return [{
      key: 'result',
      label: '完成',
      status: 'completed',
      eventIndex: 0,
      childRunId: null,
    }];
  }
  return allSteps;
}

export type SideRunDraft = {
  run: StreamState;
  showPendingBubble: boolean;
  showStreamBlock: boolean;
};

export function buildSidePanelDraft(run: StreamState): SideRunDraft {
  return {
    run,
    showPendingBubble: !!run.pendingUserMessage,
    showStreamBlock: run.status !== 'idle',
  };
}

export function getSideRunGroupLabel(kind: string): string {
  if (kind === 'side_question') return '旁路问题';
  if (kind === 'subagent') return '后台分支';
  if (kind === 'command') return '后台命令';
  if (kind === 'workflow') return 'Workflow';
  if (kind === 'direct_response') return '命令响应';
  return kind;
}

export function getSideRunTitle(run: StreamState): string {
  const metadata = run.metadata || {};
  const candidates = [
    run.summary,
    typeof metadata.command === 'string' ? metadata.command : '',
    typeof metadata.workflow_step_name === 'string' ? metadata.workflow_step_name : '',
    typeof metadata.agent_name === 'string' ? metadata.agent_name : '',
    typeof metadata.original_slash_input === 'string' ? metadata.original_slash_input : '',
    typeof metadata.delegated_task === 'string' ? metadata.delegated_task : '',
    run.pendingUserMessage,
  ];
  return candidates.find((value) => typeof value === 'string' && value.trim().length > 0)?.trim()
    || `${getSlashRunLabel(run.kind, run.pendingUserMessage)} · ${run.runId.slice(0, 12)}`;
}

export function getSideRunStatusText(run: StreamState): string {
  if (run.status === 'streaming') return '运行中';
  if (run.status === 'waiting_approval') return '等待审批';
  if (run.status === 'completed') return '已完成';
  if (run.status === 'error') return '出错';
  if (run.status === 'stopped') return '已停止';
  return run.status;
}

export function getSideRunStatusColor(run: StreamState): string {
  if (run.status === 'completed') return 'var(--fg-tertiary)';
  if (run.status === 'error') return 'var(--destructive)';
  if (run.status === 'stopped') return 'var(--fg-tertiary)';
  if (run.status === 'waiting_approval') return 'var(--icon-accent)';
  return 'var(--icon-accent)';
}
