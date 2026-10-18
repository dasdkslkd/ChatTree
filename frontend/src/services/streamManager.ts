import type {
  SendMessageRequest,
  GenerationRate,
  UsageInfo,
} from '../types/message';
import type { TranscriptItem, TranscriptPatch } from '../types/transcript';
import type { RunRecord, RunStreamEvent, RunTimelineProjection } from '../types/run';
import { messageApi } from '../api/message';
import { runsApi, type RunStartResponse } from '../api/runs';
import { ChatTreeApiError } from '../api/errors';
import { slashRegistry } from './slashRegistry';
import { flushPerfEvents } from '../perf/client';
import { perfNow, recordMark, recordSpan } from '../perf/marks';
import { waitForReconnect } from '../utils/streaming';

export interface StreamState {
  runId: string;
  version: number;
  status: 'idle' | 'streaming' | 'waiting_approval' | 'stopping' | 'completed' | 'error' | 'stopped';
  content: string;
  anchorNodeId: string | null;
  nodeId: string | null;
  targetNodeId: string | null;
  conversationId: string;
  kind: string;
  createdByRunId: string | null;
  cancellationParentRunId: string | null;
  summary: string;
  metadata: Record<string, unknown>;
  timeline: RunTimelineProjection | null;
  usage: UsageInfo | null;
  generationRate: GenerationRate | null;
  errorMessage: string | null;
  abortController: AbortController | null;
  pendingUserMessage: string | null;
  toolPermissionMode: string | null;
  taskContextMode: 'attached' | 'detached' | null;
  createdAt: number;
}

type StatusListener = (conversationId: string) => void;

type TranscriptPatchListener = (patch: TranscriptPatch, sourceRun: Readonly<StreamState>) => void;
export type PlanActionKind = 'answer' | 'approve' | 'reject';
type TranscriptPatchStreamFactory = (signal: AbortSignal) => AsyncGenerator<TranscriptPatch, void>;

interface FinishInfo {
  conversationId: string;
  runId: string;
  status: 'completed' | 'error' | 'stopped';
  drained: boolean;
  nodeId: string | null;
  targetNodeId: string | null;
  controller: AbortController | null;
}
type FinishListener = (info: FinishInfo) => void;

function mapRunStatus(status: unknown): 'streaming' | 'waiting_approval' | 'stopping' | 'completed' | 'error' | 'stopped' | null {
  if (status === 'queued' || status === 'running' || status === 'reconnecting') return 'streaming';
  if (status === 'waiting_approval') return 'waiting_approval';
  if (status === 'stopping') return 'stopping';
  if (status === 'complete' || status === 'completed') return 'completed';
  if (status === 'error' || status === 'failed') return 'error';
  if (status === 'stopped' || status === 'cancelled' || status === 'interrupted') return 'stopped';
  return null;
}

function normalizeTaskContextMode(value: unknown): 'attached' | 'detached' | null {
  return value === 'attached' || value === 'detached' ? value : null;
}

function getTranscriptItemRunId(item: TranscriptItem): string | null {
  switch (item.type) {
    case 'assistant_process':
    case 'plan_question':
    case 'plan_approval':
    case 'tool_approval':
    case 'run_status':
    case 'prune_summary':
      return item.run_id;
    default:
      return null;
  }
}

export class StreamManager {
  private streams = new Map<string, StreamState>();
  private runsByConversation = new Map<string, Set<string>>();
  private conversationSnapshots = new Map<string, { signature: string; states: StreamState[] }>();
  private listeners = new Set<StatusListener>();
  private finishListeners = new Set<FinishListener>();
  private transcriptPatchListeners = new Set<TranscriptPatchListener>();
  private pendingNotifyHandles = new Map<string, { handle: number; kind: 'animationFrame' | 'timeout' }>();
  private runAliases = new Map<string, string>();
  private tempSeq = 0;

  getState(conversationId: string): Readonly<StreamState> | undefined {
    const states = this.getConversationStates(conversationId)
      .filter((state) => state.status === 'streaming' || state.status === 'waiting_approval' || state.status === 'stopped' || state.status === 'error');
    const streaming = states
      .filter((state) => state.status === 'streaming' || state.status === 'waiting_approval')
      .sort((a, b) => b.createdAt - a.createdAt)[0];
    if (streaming) return streaming;
    return states.sort((a, b) => b.createdAt - a.createdAt)[0];
  }

  getConversationStates(conversationId: string): StreamState[] {
    const ids = this.runsByConversation.get(conversationId);
    const states = ids ? [...ids]
      .map((id) => this.streams.get(id))
      .filter((state): state is StreamState => Boolean(state)) : [];
    const signature = states.map((state) => `${state.runId}:${state.version}`).join('|');
    const cached = this.conversationSnapshots.get(conversationId);
    if (cached?.signature === signature) return cached.states;
    this.conversationSnapshots.set(conversationId, { signature, states });
    return states;
  }

  isStreaming(conversationId?: string): boolean {
    const states = conversationId ? this.getConversationStates(conversationId) : [...this.streams.values()];
    return states.some((state) => state.status === 'streaming' || state.status === 'waiting_approval' || state.status === 'stopping');
  }

  getStreamingConversationIds(): string[] {
    const ids: string[] = [];
    for (const [conversationId, runIds] of this.runsByConversation.entries()) {
      if ([...runIds].some((runId) => {
        const status = this.streams.get(runId)?.status;
        return status === 'streaming' || status === 'waiting_approval' || status === 'stopping';
      })) {
        ids.push(conversationId);
      }
    }
    return ids;
  }

  subscribe(listener: StatusListener): () => void {
    this.listeners.add(listener);
    return () => this.listeners.delete(listener);
  }

  onFinish(listener: FinishListener): () => void {
    this.finishListeners.add(listener);
    return () => this.finishListeners.delete(listener);
  }

  onTranscriptPatch(listener: TranscriptPatchListener): () => void {
    this.transcriptPatchListeners.add(listener);
    return () => this.transcriptPatchListeners.delete(listener);
  }

  hasRun(runId: string): boolean {
    return this.streams.has(this.resolveRunId(runId));
  }

  private emitNotify(conversationId: string) {
    const started = perfNow();
    this.listeners.forEach((listener) => listener(conversationId));
    recordSpan('stream_manager.emit_notify', started, {
      conversation_id: conversationId,
      listener_count: this.listeners.size,
    });
  }

  private clearPendingNotify(conversationId: string) {
    const pending = this.pendingNotifyHandles.get(conversationId);
    if (!pending) return;
    if (pending.kind === 'animationFrame' && typeof window.cancelAnimationFrame === 'function') {
      window.cancelAnimationFrame(pending.handle);
    } else {
      window.clearTimeout(pending.handle);
    }
    this.pendingNotifyHandles.delete(conversationId);
  }

  private notify(conversationId: string, immediate = false) {
    recordMark('stream_manager.notify', {
      conversation_id: conversationId,
      immediate,
      pending: this.pendingNotifyHandles.has(conversationId),
    });
    if (immediate) {
      this.clearPendingNotify(conversationId);
      this.emitNotify(conversationId);
      return;
    }
    if (this.pendingNotifyHandles.has(conversationId)) return;
    if (typeof window.requestAnimationFrame === 'function') {
      const handle = window.requestAnimationFrame(() => {
        this.pendingNotifyHandles.delete(conversationId);
        this.emitNotify(conversationId);
      });
      this.pendingNotifyHandles.set(conversationId, { handle, kind: 'animationFrame' });
      return;
    }
    const handle = window.setTimeout(() => {
      this.pendingNotifyHandles.delete(conversationId);
      this.emitNotify(conversationId);
    }, 50);
    this.pendingNotifyHandles.set(conversationId, { handle, kind: 'timeout' });
  }

  private notifyFinish(info: FinishInfo) {
    this.finishListeners.forEach((listener) => listener(info));
  }

  private notifyTranscriptPatch(patch: TranscriptPatch, sourceRun: Readonly<StreamState>) {
    this.transcriptPatchListeners.forEach((listener) => listener(patch, sourceRun));
  }

  private addToConversation(conversationId: string, runId: string) {
    const set = this.runsByConversation.get(conversationId) ?? new Set<string>();
    set.add(runId);
    this.runsByConversation.set(conversationId, set);
  }

  private replaceRunId(oldRunId: string, newRunId: string) {
    const state = this.streams.get(oldRunId);
    if (!state || oldRunId === newRunId || this.streams.has(newRunId)) return oldRunId;
    this.streams.delete(oldRunId);
    this.streams.set(newRunId, { ...state, runId: newRunId });
    this.runAliases.set(oldRunId, newRunId);
    const set = this.runsByConversation.get(state.conversationId);
    if (set) {
      set.delete(oldRunId);
      set.add(newRunId);
    }
    return newRunId;
  }

  resolveRunId(runId: string): string {
    let current = runId;
    const seen = new Set<string>();
    while (!seen.has(current)) {
      const next = this.runAliases.get(current);
      if (next === undefined) break;
      seen.add(current);
      current = next;
    }
    return current;
  }

  areRunsInactive(runIds: string[]): boolean {
    return runIds.every((runId) => {
      const resolved = this.resolveRunId(runId);
      const status = this.streams.get(resolved)?.status;
      return status !== 'streaming' && status !== 'waiting_approval' && status !== 'stopping';
    });
  }

  private applyTranscriptPatchChunk(runId: string, patch: TranscriptPatch, publishTranscript = true): string {
    let state = this.streams.get(runId);
    if (!state) return runId;
    const patchRunId = patch.run_id;
    if (runId.startsWith('client_') && patchRunId && patchRunId !== runId) {
      runId = this.replaceRunId(runId, patchRunId);
      state = this.streams.get(runId);
      if (!state) return runId;
    }

    const renderedItems = patch.operations
      .filter((operation) => operation.op === 'upsert')
      .map((operation) => operation.item);
    const nodeId = patch.node_id || state.nodeId;
    const ownItems = renderedItems.filter((item) => getTranscriptItemRunId(item) === runId);
    const statusItem = ownItems.find((item) => item.type === 'run_status')
      ?? ownItems.find((item) => item.type === 'assistant_process');
    const usage = statusItem?.type === 'run_status' ? statusItem.usage ?? state.usage : state.usage;
    const generationRate = statusItem?.type === 'run_status' ? statusItem.generation_rate ?? state.generationRate : state.generationRate;
    const mappedStatus = mapRunStatus(statusItem?.status);
    const answerItem = renderedItems.find((item) => item.type === 'assistant_answer');
    const nextStatus = mappedStatus ?? state.status;
    const nextErrorMessage = nextStatus === 'error' && statusItem && 'message' in statusItem
      ? statusItem.message?.trim() || state.errorMessage
      : state.errorMessage;
    const userMessageItem = renderedItems.find((item) => item.type === 'user_message');
    const nextToolPermissionMode = (userMessageItem && 'tool_permission_mode' in userMessageItem)
      ? (userMessageItem as { tool_permission_mode?: string | null }).tool_permission_mode ?? state.toolPermissionMode
      : state.toolPermissionMode;

    const nextState = {
      ...state,
      version: state.version + 1,
      status: nextStatus,
      content: publishTranscript && typeof answerItem?.content === 'string' ? answerItem.content : state.content,
      nodeId,
      targetNodeId: nodeId,
      conversationId: patch.conversation_id || state.conversationId,
      errorMessage: nextErrorMessage,
      toolPermissionMode: nextToolPermissionMode,
      usage,
      generationRate,
    };
    this.streams.set(runId, nextState);
    if (publishTranscript) this.notifyTranscriptPatch(patch, nextState);
    const stateChanged = state.usage !== usage
      || state.generationRate !== generationRate
      || state.status !== nextStatus
      || state.errorMessage !== nextErrorMessage
      || state.toolPermissionMode !== nextToolPermissionMode
      || state.nodeId !== nodeId
      || state.conversationId !== (patch.conversation_id || state.conversationId);
    if (state.kind !== 'chat' || stateChanged) {
      this.notify(patch.conversation_id || state.conversationId);
    }
    return runId;
  }

  private createState(
    runId: string,
    conversationId: string,
    controller: AbortController | null,
    pendingUserMessage: string | null,
    nodeId: string | null,
    kind = 'chat',
    anchorNodeId?: string | null,
  ): StreamState {
    return {
      runId,
      version: 1,
      status: 'streaming',
      content: '',
      anchorNodeId: anchorNodeId ?? nodeId,
      nodeId,
      targetNodeId: nodeId,
      conversationId,
      kind,
      createdByRunId: null,
      cancellationParentRunId: null,
      summary: '',
      metadata: {},
      timeline: null,
      usage: null,
      generationRate: null,
      errorMessage: null,
      abortController: controller,
      pendingUserMessage,
      toolPermissionMode: null,
      taskContextMode: null,
      createdAt: Date.now(),
    };
  }

  trackRun(run: RunRecord): void {
    const runId = run.run_id;
    const mappedStatus = mapRunStatus(run.status);
    if (!runId || !mappedStatus) return;
    const existing = this.streams.get(runId);
    const createdAt = Number(run.created_at || 0);
    const normalizedCreatedAt = createdAt > 0 && createdAt < 1_000_000_000_000
      ? createdAt * 1000
      : createdAt || Date.now();
    const base = existing ?? this.createState(
      runId,
      run.conversation_id,
      null,
      null,
      run.target_node_id ?? null,
      run.kind,
      run.anchor_node_id ?? null,
    );
    const metadata = run.metadata ?? base.metadata;
    const toolPermissionMode = typeof metadata.permission_mode === 'string'
      ? metadata.permission_mode
      : base.toolPermissionMode;
    const errorMessage = mappedStatus === 'error' && typeof metadata.error === 'string'
      ? metadata.error
      : base.errorMessage;
    const timeline = run.timeline ?? base.timeline;
    const timelineContent = typeof timeline?.run_result?.content === 'string'
      ? timeline.run_result.content
      : base.content;
    if (
      existing
      && existing.status === mappedStatus
      && existing.anchorNodeId === (run.anchor_node_id ?? existing.anchorNodeId)
      && existing.targetNodeId === (run.target_node_id ?? existing.targetNodeId)
      && existing.conversationId === run.conversation_id
      && existing.kind === run.kind
      && existing.createdByRunId === (run.created_by_run_id ?? null)
      && existing.cancellationParentRunId === (run.cancellation_parent_run_id ?? null)
      && existing.summary === (run.summary ?? existing.summary)
      && existing.toolPermissionMode === toolPermissionMode
      && existing.createdAt === normalizedCreatedAt
      && existing.errorMessage === errorMessage
      && existing.content === timelineContent
      && existing.timeline?.revision === timeline?.revision
      && JSON.stringify(existing.metadata) === JSON.stringify(metadata)
    ) return;
    const next: StreamState = {
      ...base,
      version: existing ? base.version + 1 : base.version,
      status: mappedStatus,
      anchorNodeId: run.anchor_node_id ?? base.anchorNodeId,
      nodeId: run.target_node_id ?? base.nodeId,
      targetNodeId: run.target_node_id ?? base.targetNodeId,
      conversationId: run.conversation_id,
      kind: run.kind,
      createdByRunId: run.created_by_run_id ?? null,
      cancellationParentRunId: run.cancellation_parent_run_id ?? null,
      summary: run.summary ?? base.summary,
      metadata,
      timeline,
      content: timelineContent,
      toolPermissionMode,
      createdAt: normalizedCreatedAt,
      errorMessage,
    };
    this.streams.set(runId, next);
    this.addToConversation(run.conversation_id, runId);
    this.notify(run.conversation_id, true);
  }

  async reconcileRuns(conversationId: string, activeRuns: RunRecord[]): Promise<number> {
    const activeRunIds = new Set(activeRuns.map((run) => run.run_id));
    for (const run of activeRuns) this.trackRun(run);
    const unresolved = this.getConversationStates(conversationId)
      .filter((state) => (
        state.status === 'streaming'
        || state.status === 'waiting_approval'
        || state.status === 'stopping'
      ))
      .filter((state) => !activeRunIds.has(state.runId));
    if (unresolved.length === 0) return 0;
    const persistedRuns = await Promise.all(unresolved.map(async (state) => {
      try {
        return await runsApi.get(state.runId);
      } catch (error) {
        if (!(error instanceof ChatTreeApiError) || error.status !== 404) throw error;
        this.cleanupRun(state.runId);
        return null;
      }
    }));
    for (const run of persistedRuns) {
      if (!run) continue;
      if (this.areRunsInactive([run.run_id])) continue;
      this.trackRun(run);
      const status = mapRunStatus(run.status);
      if ((run.kind === 'chat' || run.kind === 'direct_response') && (status === 'completed' || status === 'error' || status === 'stopped')) {
        // 冻结期间结束的运行仍可能挂着旧响应；确认终态后读取完整终态投影。
        this.detachRun(run.run_id);
        await this.resumeStream(run.run_id);
      }
    }
    return this.getConversationStates(conversationId).filter((state) => (
      state.status === 'streaming'
      || state.status === 'waiting_approval'
      || state.status === 'stopping'
    )).length;
  }

  async startStream(
    conversationId: string,
    request: SendMessageRequest,
    pendingUserMessage: string | null = null,
    requestNodeId?: string,
    anchorNodeId?: string | null,
    onStarted?: (started: RunStartResponse) => void,
    subscriptionSignal?: AbortSignal,
  ): Promise<RunStartResponse | null> {
    let runId = `client_${Date.now()}_${this.tempSeq++}`;
    const abortController = new AbortController();
    const slash = slashRegistry.match(request.content);
    const state = this.createState(
      runId,
      conversationId,
      abortController,
      slash?.command.name === 'prune-summary' ? null : pendingUserMessage,
      null,
      slash?.command.run_kind || 'chat',
      anchorNodeId ?? requestNodeId ?? null,
    );
    state.taskContextMode = normalizeTaskContextMode(request.task_context_mode);
    if (slash) {
      state.metadata.slash_command = {
        name: slash.command.name,
        args: slash.args,
        tool_policy: slash.command.tool_policy,
        persistence_policy: slash.command.persistence_policy,
        run_kind: slash.command.run_kind,
      };
    }
    this.streams.set(runId, state);
    this.addToConversation(conversationId, runId);
    this.notify(conversationId, true);
    const payload = {
      ...request,
      parent_node_id: requestNodeId ?? request.parent_node_id ?? null,
      focus_new_node: request.focus_new_node ?? true,
    };
    const idempotencyKey = typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function'
      ? crypto.randomUUID()
      : `message-${Date.now()}-${Math.random().toString(36).slice(2)}`;
    try {
      const started = await messageApi.startRun(
        conversationId,
        payload,
        idempotencyKey,
        abortController.signal,
      );
      runId = this.replaceRunId(runId, started.run_id);
      const acceptedState = this.streams.get(runId);
      if (!acceptedState) return null;
      const acceptedStatus = mapRunStatus(started.status);
      const canonicalStatus = acceptedStatus ?? acceptedState.status;
      if (
        canonicalStatus !== acceptedState.status
        || started.kind !== acceptedState.kind
        || started.anchor_node_id !== acceptedState.anchorNodeId
        || started.target_node_id !== acceptedState.targetNodeId
      ) {
        this.streams.set(runId, {
          ...acceptedState,
          version: acceptedState.version + 1,
          status: canonicalStatus,
          kind: started.kind,
          anchorNodeId: started.anchor_node_id,
          targetNodeId: started.target_node_id,
        });
        this.notify(conversationId, true);
      }
      onStarted?.(started);
      if (started.kind === 'subagent') {
        this.detachRun(runId);
        return started;
      }
      await this.consume(
        runId,
        abortController,
        () => runsApi.attach(runId, { signal: abortController.signal }),
        subscriptionSignal,
      );
      return started;
    } catch (err) {
      const status = err instanceof Error && err.name === 'AbortError' ? 'stopped' : 'error';
      const state = this.streams.get(runId);
      if (!state) return null;
      const finalState = {
        ...state,
        version: state.version + 1,
        status,
        errorMessage: status === 'error' && err instanceof Error ? err.message : state.errorMessage,
      } as StreamState;
      this.streams.set(runId, finalState);
      this.notify(finalState.conversationId, true);
      this.notifyFinish({
        conversationId: finalState.conversationId,
        runId,
        status,
        drained: false,
        nodeId: finalState.nodeId,
        targetNodeId: finalState.targetNodeId,
        controller: abortController,
      });
      return null;
    }
  }

  async resumeStream(runId: string, subscriptionSignal?: AbortSignal): Promise<void> {
    if (subscriptionSignal?.aborted) return;
    const existing = this.streams.get(runId);
    if (existing?.abortController && !existing.abortController.signal.aborted) return;
    const run = await runsApi.get(runId);
    if (subscriptionSignal?.aborted) return;
    // 活动运行轮询不能抢在父订阅收尾前消费同节点续写，否则旧终态可能覆盖新投影。
    const creator = run.created_by_run_id ? this.streams.get(run.created_by_run_id) : null;
    if (run.kind === 'chat' && creator?.abortController && run.anchor_node_id === creator.targetNodeId) return;
    const current = this.streams.get(runId);
    if (current?.abortController && !current.abortController.signal.aborted) return;
    this.trackRun(run);
    const tracked = this.streams.get(runId);
    if (!tracked) throw new Error(`无法注册运行 ${runId}`);
    const abortController = new AbortController();
    const state: StreamState = {
      ...tracked,
      version: tracked.version + 1,
      abortController,
    };
    this.streams.set(runId, state);
    this.notify(state.conversationId, true);
    await this.consume(
      runId,
      abortController,
      () => runsApi.attach(runId, { signal: abortController.signal }),
      subscriptionSignal,
    );
  }

  async retryRun(runId: string, onStarted: (started: RunStartResponse) => Promise<void>, subscriptionSignal?: AbortSignal): Promise<void> {
    const started = await runsApi.retry(runId);
    this.cleanupRun(runId);
    await onStarted(started);
    await this.resumeStream(started.run_id, subscriptionSignal);
  }

  async startPlanActionStream(
    conversationId: string,
    nodeId: string,
    action: PlanActionKind,
    openStream: TranscriptPatchStreamFactory,
  ): Promise<void> {
    const runId = `client_plan_${action}_${Date.now()}_${this.tempSeq++}`;
    const abortController = new AbortController();
    const state = this.createState(
      runId,
      conversationId,
      abortController,
      null,
      nodeId,
      'chat',
      nodeId,
    );
    state.metadata = { plan_action: action };
    this.streams.set(runId, state);
    this.addToConversation(conversationId, runId);
    this.notify(conversationId, true);
    await this.consumeTranscriptPatchOnly(runId, () => openStream(abortController.signal));
  }

  private async consume(
    initialRunId: string,
    subscriptionController: AbortController,
    openStream: () => AsyncGenerator<RunStreamEvent, void>,
    subscriptionSignal?: AbortSignal,
  ): Promise<void> {
    const detach = () => {
      if (this.streams.get(initialRunId)?.abortController === subscriptionController) {
        this.detachRun(initialRunId);
      }
    };
    if (subscriptionSignal?.aborted) {
      detach();
      return;
    }
    subscriptionSignal?.addEventListener('abort', detach, { once: true });
    let runId = initialRunId;
    let drained = false;
    let finishStatus: 'completed' | 'error' | 'stopped' = 'completed';
    let caughtError: unknown = null;
    const discoveredChatRuns = new Set<string>();

    try {
      let streamFactory = openStream;
      let reconnectAttempt = 0;
      while (true) {
        try {
          for await (const chunk of streamFactory()) {
            if (this.streams.get(runId)?.abortController !== subscriptionController) return;
            const applyStarted = perfNow();
            if (chunk.type === 'run_updated') {
              this.trackRun(chunk.run);
              drained = false;
              continue;
            }
            if (chunk.type === 'run_discovered') {
              this.trackRun(chunk.run);
              if (chunk.run.kind === 'chat') discoveredChatRuns.add(chunk.run.run_id);
              recordSpan('stream_manager.apply_control_event', applyStarted, {
                run_id: runId,
                event_type: chunk.type,
                discovered_run_id: chunk.run.run_id,
              });
              continue;
            }
            runId = this.applyTranscriptPatchChunk(runId, chunk);
            drained = true;
            recordSpan('stream_manager.apply_chunk', applyStarted, {
              run_id: runId,
              revision: chunk.revision,
              operation_count: chunk.operations.length,
            });
            const state = this.streams.get(runId);
            const mappedStatus = state?.status ?? null;
            if (mappedStatus === 'error') finishStatus = 'error';
            else if (mappedStatus === 'stopped') finishStatus = 'stopped';
            else if (mappedStatus === 'completed') finishStatus = 'completed';
            if (!state || state.abortController?.signal.aborted) break;
          }
          break;
        } catch (err) {
          const state = this.streams.get(runId);
          if (
            !state
            || state.abortController !== subscriptionController
            || subscriptionController.signal.aborted
            || runId.startsWith('client_')
            || (err instanceof ChatTreeApiError && !err.retryable)
          ) {
            throw err;
          }
          const signal = subscriptionController.signal;
          try {
            await runsApi.get(runId);
          } catch (statusError) {
            if (statusError instanceof ChatTreeApiError && !statusError.retryable) {
              throw err;
            }
          }
          await waitForReconnect(reconnectAttempt++, signal);
          streamFactory = () => runsApi.attach(runId, { signal });
        }
      }
      const state = this.streams.get(runId);
      if (drained && (state?.kind === 'command' || state?.kind === 'workflow') && state.abortController === subscriptionController) {
        const run = await runsApi.get(runId);
        if (this.streams.get(runId)?.abortController === subscriptionController) this.trackRun(run);
      }
    } catch (err) {
      const current = this.streams.get(runId);
      if (!current || current.abortController !== subscriptionController) return;
      caughtError = err;
      finishStatus = err instanceof Error && err.name === 'AbortError' ? 'stopped' : 'error';
    } finally {
      subscriptionSignal?.removeEventListener('abort', detach);
    }
    const finalState = this.finalizeConsumption(
      runId,
      finishStatus,
      caughtError,
      subscriptionController,
    );
    if (!finalState) return;
    this.notifyFinish({
      conversationId: finalState.conversationId,
      runId,
      status: finalState.status === 'error' ? 'error' : finalState.status === 'stopped' ? 'stopped' : 'completed',
      drained,
      nodeId: finalState.nodeId,
      targetNodeId: finalState.targetNodeId,
      controller: finalState.abortController,
    });
    void flushPerfEvents();
    // 已完成的子运行也通过现有订阅接口读取终态投影，不依赖轮询捕捉短暂活动状态。
    await Promise.all([...discoveredChatRuns].map((childRunId) => this.resumeStream(childRunId, subscriptionSignal)));
  }

  private async consumeTranscriptPatchOnly(
    initialRunId: string,
    openStream: () => AsyncGenerator<TranscriptPatch, void>,
  ): Promise<void> {
    let runId = initialRunId;
    let finishStatus: 'completed' | 'error' | 'stopped' = 'completed';
    let caughtError: unknown = null;

    try {
      for await (const patch of openStream()) {
        if (patch?.type !== 'transcript_patch') {
          throw new Error('Unexpected plan action stream event: expected transcript_patch');
        }
        const applyStarted = perfNow();
        // 计划操作的响应同时驱动生产任务，隐藏时保留请求，仅停止详细内容进入页面。
        runId = this.applyTranscriptPatchChunk(runId, patch, !document.hidden);
        recordSpan('stream_manager.apply_plan_action_patch', applyStarted, {
          run_id: runId,
          revision: patch.revision,
          operation_count: patch.operations.length,
        });
        const state = this.streams.get(runId);
        if (!state || state.abortController?.signal.aborted) break;
      }
    } catch (err) {
      caughtError = err;
      finishStatus = err instanceof Error && err.name === 'AbortError' ? 'stopped' : 'error';
    }
    const finalState = this.finalizeConsumption(runId, finishStatus, caughtError);
    if (finalState && !caughtError && finalState.status !== 'error') {
      this.cleanupRun(runId);
    }
    void flushPerfEvents();
    if (caughtError) throw caughtError;
  }

  private finalizeConsumption(
    runId: string,
    fallbackStatus: 'completed' | 'error' | 'stopped',
    error: unknown,
    expectedController?: AbortController,
  ): StreamState | null {
    const state = this.streams.get(runId);
    if (!state || (expectedController && state.abortController !== expectedController)) {
      return null;
    }
    const status = error
      ? fallbackStatus
      : state.status === 'streaming'
        ? fallbackStatus
        : state.status === 'stopping'
          ? 'stopped'
          : state.status;
    const finalState = {
      ...state,
      version: state.version + 1,
      status,
      errorMessage: status === 'error' && error instanceof Error
        ? error.message
        : state.errorMessage,
      abortController: null,
    };
    this.streams.set(runId, finalState);
    this.notify(finalState.conversationId, true);
    return finalState;
  }

  async stopRun(runId: string): Promise<void> {
    const state = this.streams.get(runId);
    if (!state || (state.status !== 'streaming' && state.status !== 'waiting_approval' && state.status !== 'stopping')) return;
    this.streams.set(runId, { ...state, version: state.version + 1, status: 'stopping' });
    this.notify(state.conversationId, true);
    if (runId.startsWith('client_')) {
      state.abortController?.abort();
      return;
    }
    await runsApi.stop(runId);
  }

  detachRun(runId: string): void {
    const state = this.streams.get(runId);
    const controller = state?.abortController;
    if (!state || !controller) return;
    this.streams.set(runId, {
      ...state,
      version: state.version + 1,
      abortController: null,
    });
    controller.abort();
    this.notify(state.conversationId, true);
  }

  cleanup(conversationId: string): void {
    for (const state of this.getConversationStates(conversationId)) {
      this.cleanupRun(state.runId);
    }
    this.notify(conversationId);
  }

  cleanupRun(runId: string): void {
    const state = this.streams.get(runId);
    if (!state) return;
    state.abortController?.abort();
    this.streams.delete(runId);
    const set = this.runsByConversation.get(state.conversationId);
    set?.delete(runId);
    if (set && set.size === 0) this.runsByConversation.delete(state.conversationId);
    this.conversationSnapshots.delete(state.conversationId);
    this.notify(state.conversationId, true);
  }

  archiveRun(runId: string): StreamState | null {
    const resolvedRunId = this.resolveRunId(runId);
    const state = this.streams.get(resolvedRunId);
    if (!state) return null;
    const archived: StreamState = {
      ...state,
      runId: resolvedRunId,
      abortController: null,
    };
    this.cleanupRun(resolvedRunId);
    return archived;
  }

  cleanupIfController(conversationId: string, controller: AbortController | null, runId?: string): void {
    const states = runId ? [this.streams.get(runId)] : this.getConversationStates(conversationId);
    for (const state of states) {
      if (state?.abortController === controller) {
        this.cleanupRun(state.runId);
      }
    }
  }

  resetAll(): void {
    for (const state of this.streams.values()) {
      state.abortController?.abort();
    }
    for (const conversationId of this.pendingNotifyHandles.keys()) {
      this.clearPendingNotify(conversationId);
    }
    this.streams.clear();
    this.runsByConversation.clear();
    this.conversationSnapshots.clear();
    this.runAliases.clear();
    this.listeners.clear();
    this.finishListeners.clear();
    this.transcriptPatchListeners.clear();
    this.pendingNotifyHandles.clear();
  }
}

export const streamManager = new StreamManager();
