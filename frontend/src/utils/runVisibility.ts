export interface BranchRunLike {
  runId?: string;
  kind: string;
  status: string;
  anchorNodeId: string | null;
  nodeId: string | null;
  targetNodeId: string | null;
  createdByRunId?: string | null;
  cancellationParentRunId?: string | null;
  metadata?: Record<string, unknown>;
}

export function isPruneSummaryRun(run: BranchRunLike): boolean {
  const command = run.metadata?.slash_command as { name?: string } | undefined;
  return run.kind === 'direct_response' && command?.name === 'prune-summary';
}

export function getBranchNodeIds(nodes: ReadonlyArray<{ id: string; parent_id: string | null }>, tipNodeId: string | null): Set<string> {
  // 按叶节点到根节点排序，供可见性判断和节点增量拼接共同使用。
  const byId = new Map(nodes.map((node) => [node.id, node]));
  const ids = new Set<string>();
  let node = tipNodeId ? byId.get(tipNodeId) : undefined;
  while (node) {
    ids.add(node.id);
    node = node.parent_id ? byId.get(node.parent_id) : undefined;
  }
  return ids;
}

function getRunTargetNodeId(run: BranchRunLike): string | null {
  return run.targetNodeId || run.nodeId || null;
}

function isRunAnchorVisibleOnSelectedBranch(
  anchorNodeId: string | null,
  selectedBranchTipId: string | null,
  currentBranchNodeIds: Set<string>,
): boolean {
  if (!anchorNodeId) return true;
  return anchorNodeId === selectedBranchTipId || currentBranchNodeIds.has(anchorNodeId);
}

export function isRunVisibleInSelectedTranscript(
  run: BranchRunLike,
  selectedBranchTipId: string | null,
  currentBranchNodeIds: Set<string>,
): boolean {
  const targetNodeId = getRunTargetNodeId(run);
  if (!targetNodeId) {
    return !run.anchorNodeId || run.anchorNodeId === selectedBranchTipId;
  }
  return targetNodeId === selectedBranchTipId || currentBranchNodeIds.has(targetNodeId);
}

export function isDetachedRunView(
  run: BranchRunLike,
  selectedBranchTipId: string | null,
  currentBranchNodeIds: Set<string>,
): boolean {
  if (isPruneSummaryRun(run)) return false;
  if (!['side_question', 'subagent', 'command', 'workflow', 'workflow_step', 'direct_response'].includes(run.kind)) return false;
  return isRunAnchorVisibleOnSelectedBranch(run.anchorNodeId, selectedBranchTipId, currentBranchNodeIds);
}

export function shouldPatchRunIntoMainConversation(run: BranchRunLike): boolean {
  return run.kind === 'chat' || isPruneSummaryRun(run);
}

export function isRunBlockingSelectedBranch(
  run: BranchRunLike,
  selectedBranchTipId: string | null,
  currentBranchNodeIds: Set<string>,
): boolean {
  return run.kind === 'chat'
    && (run.status === 'streaming' || run.status === 'waiting_approval')
    && isRunVisibleInSelectedTranscript(run, selectedBranchTipId, currentBranchNodeIds);
}

export function isRunStoppableFromSelectedBranch(
  run: BranchRunLike,
  selectedBranchTipId: string | null,
  currentBranchNodeIds: Set<string>,
): boolean {
  if (run.status !== 'streaming' && run.status !== 'waiting_approval' && run.status !== 'stopping') return false;
  return isRunBlockingSelectedBranch(run, selectedBranchTipId, currentBranchNodeIds)
    || (isPruneSummaryRun(run) && isRunVisibleInSelectedTranscript(run, selectedBranchTipId, currentBranchNodeIds));
}

export function getStoppableRunIdsForSelectedBranch<T extends BranchRunLike & { runId: string }>(
  runs: T[],
  selectedBranchTipId: string | null,
  currentBranchNodeIds: Set<string>,
): string[] {
  const activeRuns = runs.filter((run) =>
    run.status === 'streaming' || run.status === 'waiting_approval' || run.status === 'stopping'
  );
  const stopIds = new Set(
    activeRuns
      .filter((run) => isRunStoppableFromSelectedBranch(run, selectedBranchTipId, currentBranchNodeIds))
      .map((run) => run.runId),
  );
  let changed = true;
  while (changed) {
    changed = false;
    for (const run of activeRuns) {
      if (stopIds.has(run.runId)) continue;
      if (run.cancellationParentRunId && stopIds.has(run.cancellationParentRunId)) {
        stopIds.add(run.runId);
        changed = true;
      }
    }
  }
  return activeRuns
    .filter((run) => stopIds.has(run.runId))
    .map((run) => run.runId);
}
