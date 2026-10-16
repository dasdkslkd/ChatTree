import type { TranscriptPatch } from './transcript';

export type RunKind = 'chat' | 'side_question' | 'subagent' | 'command' | 'workflow' | 'workflow_step' | 'direct_response';
export type RunStatus = 'queued' | 'running' | 'waiting_approval' | 'stopping' | 'completed' | 'failed' | 'cancelled' | 'interrupted' | 'stopped';

export interface WorkflowPhaseProjection {
  state: 'started' | 'finished';
  name: string;
  data?: Record<string, unknown>;
}

export interface WorkflowLogProjection {
  message: string;
  data?: Record<string, unknown>;
}

export interface RunResultProjection {
  content?: string;
  data?: unknown;
}

export interface RunTimelineProjection {
  revision: number;
  command_output?: {
    stdout: string;
    stderr: string;
  };
  workflow_phases?: WorkflowPhaseProjection[];
  workflow_logs?: WorkflowLogProjection[];
  run_result?: RunResultProjection;
}

export interface RunRecord {
  run_id: string;
  conversation_id: string;
  kind: RunKind;
  status: RunStatus;
  anchor_node_id?: string | null;
  target_node_id?: string | null;
  created_by_run_id?: string | null;
  cancellation_parent_run_id?: string | null;
  summary?: string;
  step?: number | null;
  stream_revision: number;
  record_count?: number;
  metadata?: Record<string, unknown>;
  timeline?: RunTimelineProjection;
  created_at: number;
  updated_at: number;
  finished_at?: number | null;
}

export interface RunDiscoveredEvent {
  type: 'run_discovered';
  source_run_id: string;
  record_index: number;
  run: RunRecord;
}

export interface RunUpdatedEvent {
  type: 'run_updated';
  run: RunRecord;
}

export type RunStreamEvent = TranscriptPatch | RunDiscoveredEvent | RunUpdatedEvent;
