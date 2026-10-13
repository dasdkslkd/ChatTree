const assert = require('node:assert/strict');
const fs = require('node:fs');
const Module = require('node:module');
const path = require('node:path');
const ts = require('typescript');

require.extensions['.ts'] = function loadTs(module, filename) {
  const source = fs.readFileSync(filename, 'utf8');
  const output = ts.transpileModule(source, {
    compilerOptions: {
      module: ts.ModuleKind.CommonJS,
      target: ts.ScriptTarget.ES2022,
      esModuleInterop: true,
      importsNotUsedAsValues: ts.ImportsNotUsedAsValues.Remove,
    },
    fileName: filename,
  }).outputText;
  module._compile(output, filename);
};

class RetryableApiError extends Error {
  constructor(message) {
    super(message);
    this.retryable = true;
  }
}

const calls = { start: 0, attach: [] };
const messageApi = {
  async startRun() {
    calls.start += 1;
    return {
      run_id: 'run-1',
      created: true,
      status: 'running',
      kind: matchedRunKind || 'chat',
      anchor_node_id: matchedRunKind === 'subagent' ? 'node-fork' : null,
      target_node_id: null,
    };
  },
};
const runsApi = {
  attach: null,
  async get(runId) {
    return {
      run_id: runId,
      conversation_id: 'conv-1',
      kind: 'subagent',
      status: 'running',
      event_count: 1,
      created_at: 100,
      updated_at: 100,
    };
  },
  async listConversation() {
    throw new Error('状态校准不应加载整个会话历史');
  },
};
let matchedRunKind = null;

const originalLoad = Module._load;
const originalWindow = globalThis.window;
Module._load = function loadStub(request, parent, isMain) {
  if (request === '../api/message') return { messageApi };
  if (request === '../api/runs') return { runsApi };
  if (request === '../api/errors') return { ChatTreeApiError: RetryableApiError };
  if (request === './slashRegistry') {
    return {
      slashRegistry: {
        match: () => matchedRunKind ? { command: { run_kind: matchedRunKind } } : null,
      },
    };
  }
  if (request === '../perf/client') return { flushPerfEvents: async () => {} };
  if (request === '../perf/marks') {
    return { perfNow: () => 0, recordMark() {}, recordSpan() {} };
  }
  return originalLoad.call(this, request, parent, isMain);
};

globalThis.window = {
  setInterval: () => 1,
  clearInterval() {},
  setTimeout(callback) {
    queueMicrotask(callback);
    return 1;
  },
  clearTimeout() {},
};

function makePatch(runId, status, revision) {
  return {
    type: 'transcript_patch',
    conversation_id: 'conv-1',
    node_id: 'node-1',
    revision,
    operations: [{
      op: 'upsert',
      index: 0,
      item: { type: 'run_status', run_id: runId, status },
    }],
  };
}

function tick() {
  return new Promise((resolve) => setImmediate(resolve));
}

async function testSnapshotCachedUntilVersionChanges(StreamManager) {
  let release;
  calls.attach.length = 0;
  runsApi.attach = async function* attach(runId) {
    calls.attach.push(runId);
    yield makePatch(runId, 'running', 1);
    yield makePatch(runId, 'running', 2);
    await new Promise((resolve) => { release = resolve; });
  };
  const manager = new StreamManager();
  const started = manager.startStream('conv-1', { content: 'hello' }, 'hello');
  await tick();
  await tick();
  const first = manager.getConversationStates('conv-1');
  const second = manager.getConversationStates('conv-1');
  assert.equal(first, second, 'unchanged conversation states must share the cached array reference');
  assert.equal(first.length, 1, 'exactly one stream state must exist');
  assert.equal(first[0].version, 3, 'two patches must bump version from 1 to 3');
  release();
  await started;
}

async function testStreamStateHasNoDurationField(StreamManager) {
  calls.attach.length = 0;
  runsApi.attach = async function* attach(runId) {
    calls.attach.push(runId);
    yield makePatch(runId, 'error', 1);
  };
  const manager = new StreamManager();
  await manager.startStream('conv-1', { content: 'hello' }, 'hello');
  const state = manager.getConversationStates('conv-1')[0];
  assert.equal(state.status, 'error', 'error patch must leave the run in error state');
  assert.equal(state.duration, undefined, 'StreamState must not carry a duration field');
  assert.equal(Object.hasOwn(state, 'duration'), false, 'StreamState must not own a duration field');
}

async function testSubscribeReceivesConversationId(StreamManager) {
  const seen = [];
  calls.attach.length = 0;
  runsApi.attach = async function* attach(runId) {
    calls.attach.push(runId);
    yield makePatch(runId, 'completed', 1);
  };
  const manager = new StreamManager();
  const unsubscribe = manager.subscribe((conversationId) => seen.push(conversationId));
  try {
    await manager.startStream('conv-1', { content: 'hello' }, 'hello');
    assert.ok(seen.length > 0, 'subscriber must be notified at least once');
    assert.ok(seen.every((id) => id === 'conv-1'), `all notifications must carry conv-1, got ${JSON.stringify(seen)}`);
  } finally {
    unsubscribe();
  }
}

async function testForkRunIsVisibleWithoutAutomaticSubscription(StreamManager) {
  calls.attach.length = 0;
  matchedRunKind = 'subagent';
  const manager = new StreamManager();
  try {
    const started = await manager.startStream(
      'conv-1',
      { content: '/fork test_child_timeline' },
      '/fork test_child_timeline',
      'node-parent',
      'node-parent',
    );
    const state = manager.getConversationStates('conv-1')[0];
    assert.equal(started.anchor_node_id, 'node-fork');
    assert.equal(state.runId, 'run-1');
    assert.equal(state.kind, 'subagent');
    assert.equal(state.status, 'streaming');
    assert.equal(state.anchorNodeId, 'node-fork');
    assert.equal(state.abortController, null);
    assert.deepEqual(calls.attach, [], 'a newly started fork must wait for explicit selection before subscribing');
    manager.trackRun({
      run_id: 'run-1',
      conversation_id: 'conv-1',
      kind: 'subagent',
      status: 'completed',
      anchor_node_id: 'node-fork',
      target_node_id: null,
      event_count: 3,
      created_at: 100,
      updated_at: 200,
      finished_at: 200,
    });
    const completedState = manager.getConversationStates('conv-1')[0];
    assert.equal(completedState.status, 'completed');
    assert.equal(completedState.anchorNodeId, 'node-fork');
  } finally {
    matchedRunKind = null;
  }
}

function testTrackRunRegistersSideRunWithoutSubscribing(StreamManager) {
  calls.attach.length = 0;
  const manager = new StreamManager();
  manager.trackRun({
    run_id: 'child-1',
    conversation_id: 'conv-1',
    kind: 'subagent',
    status: 'running',
    anchor_node_id: 'node-1',
    target_node_id: null,
    created_by_run_id: 'run-parent',
    cancellation_parent_run_id: null,
    summary: 'explorer: inspect',
    event_count: 1,
    metadata: { agent_name: 'explorer' },
    created_at: 100,
    updated_at: 100,
  });

  const state = manager.getConversationStates('conv-1')[0];
  assert.equal(state.runId, 'child-1');
  assert.equal(state.kind, 'subagent');
  assert.equal(state.status, 'streaming');
  assert.equal(state.createdByRunId, 'run-parent');
  assert.equal(state.abortController, null, 'run discovery must not subscribe to the child stream');
  assert.deepEqual(calls.attach, []);
}

async function testParentControlEventDiscoversChildImmediately(StreamManager) {
  let release;
  calls.attach.length = 0;
  runsApi.attach = async function* attach(runId) {
    calls.attach.push(runId);
    yield {
      type: 'run_discovered',
      source_run_id: runId,
      event_index: 1,
      run: {
        run_id: 'child-from-patch',
        conversation_id: 'conv-1',
        kind: 'subagent',
        status: 'running',
        anchor_node_id: 'node-1',
        target_node_id: null,
        created_by_run_id: runId,
        cancellation_parent_run_id: null,
        summary: 'explorer: inspect',
        event_count: 1,
        metadata: { agent_name: 'explorer' },
        created_at: 100,
        updated_at: 100,
      },
    };
    await new Promise((resolve) => { release = resolve; });
  };
  const manager = new StreamManager();
  const started = manager.startStream('conv-1', { content: 'spawn child' }, 'spawn child');
  await tick();
  await tick();

  const child = manager.getConversationStates('conv-1')
    .find((state) => state.runId === 'child-from-patch');
  assert.ok(child, 'child_run_started must register the child before the parent finishes');
  assert.equal(child.abortController, null);
  release();
  await started;
}

async function testReconcileQueriesOnlyMissingRuns(StreamManager) {
  const previousGet = runsApi.get;
  for (const historyCount of [0, 1000]) {
    const manager = new StreamManager();
    const active = {
      run_id: 'still-active', conversation_id: 'conv-1', kind: 'subagent', status: 'running',
    };
    manager.trackRun(active);
    for (let index = 0; index < historyCount; index += 1) {
      manager.trackRun({ ...active, run_id: `history-${index}`, status: 'completed' });
    }
    for (const runId of ['child-reconcile', 'command-reconcile']) {
      manager.trackRun({ ...active, run_id: runId, kind: runId.startsWith('command') ? 'command' : 'subagent' });
    }
    const queried = [];
    runsApi.get = async (runId) => {
      queried.push(runId);
      return {
        ...active, run_id: runId, status: 'completed',
        kind: runId.startsWith('command') ? 'command' : 'subagent',
        timeline: runId.startsWith('command') ? {
          revision: 4, command_output: { stdout: '完整输出\n', stderr: '' },
        } : undefined,
      };
    };

    assert.equal(await manager.reconcileRuns('conv-1', [active]), 1);
    assert.equal(await manager.reconcileRuns('conv-1', [active]), 0);
    assert.deepEqual(queried, ['child-reconcile', 'command-reconcile'], '仅查询未确认运行，历史增长和重复校准不增加查询');
    const states = manager.getConversationStates('conv-1');
    assert.equal(states.find(state => state.runId === 'child-reconcile').status, 'completed');
    assert.deepEqual(states.find(state => state.runId === 'command-reconcile').timeline.command_output,
      { stdout: '完整输出\n', stderr: '' });
  }
  runsApi.get = previousGet;
}

function testTrackRunConsumesCanonicalCommandAndWorkflowProjections(StreamManager) {
  const manager = new StreamManager();
  manager.trackRun({
    run_id: 'command-1',
    conversation_id: 'conv-1',
    kind: 'command',
    status: 'running',
    event_count: 1,
    metadata: {
      command: 'echo ready',
      cwd: 'D:/work',
      shell_managed: true,
    },
    timeline: {
      revision: 1,
      command_output: { stdout: 'ready\n', stderr: '' },
    },
    created_at: 100,
    updated_at: 100,
  });
  const foreground = manager.getConversationStates('conv-1')[0];
  assert.equal(foreground.metadata.shell_auto_backgrounded, undefined);
  assert.deepEqual(foreground.timeline.command_output, {
    stdout: 'ready\n',
    stderr: '',
  });

  manager.trackRun({
    run_id: 'command-1',
    conversation_id: 'conv-1',
    kind: 'command',
    status: 'completed',
    event_count: 3,
    metadata: {
      command: 'echo ready',
      cwd: 'D:/work',
      shell_managed: true,
      shell_auto_backgrounded: true,
    },
    timeline: {
      revision: 3,
      command_output: { stdout: 'ready\n', stderr: '' },
      run_result: { data: { exit_code: 0, duration_seconds: 0.25 } },
    },
    created_at: 100,
    updated_at: 200,
    finished_at: 200,
  });
  const background = manager.getConversationStates('conv-1')[0];
  assert.equal(background.status, 'completed');
  assert.equal(background.metadata.shell_auto_backgrounded, true);
  assert.deepEqual(background.timeline.run_result.data, {
    exit_code: 0,
    duration_seconds: 0.25,
  });

  const workflowRun = {
    run_id: 'workflow-1',
    conversation_id: 'conv-1',
    kind: 'workflow',
    status: 'running',
    event_count: 1,
    metadata: {},
    timeline: {
      revision: 1,
      workflow_phases: [{ state: 'started', name: 'collect' }],
      workflow_logs: [],
    },
    created_at: 300,
    updated_at: 300,
  };
  manager.trackRun(workflowRun);
  const workflow = manager.getConversationStates('conv-1')
    .find((state) => state.runId === 'workflow-1');
  assert.deepEqual(workflow.timeline.workflow_phases, [
    { state: 'started', name: 'collect' },
  ]);
  manager.trackRun(structuredClone(workflowRun));
  assert.equal(manager.getConversationStates('conv-1').find((state) => state.runId === 'workflow-1'), workflow,
    '同一修订的重复快照不改变运行状态');
  manager.trackRun({ ...workflowRun, timeline: { ...workflowRun.timeline, revision: 2,
    workflow_logs: [{ message: '新增日志' }] } });
  const updatedWorkflow = manager.getConversationStates('conv-1').find((state) => state.runId === 'workflow-1');
  assert.notEqual(updatedWorkflow, workflow);
  assert.deepEqual(updatedWorkflow.timeline.workflow_logs, [{ message: '新增日志' }], '新修订必须更新完整投影');
}

async function testUsageAndRateSurviveSnapshotReplay(StreamManager) {
  const rate = { instant: 30, low: 20, peak: 40, avg: 25 };
  const inputBreakdown = { history: 0, user_input: 5, system_prompt: 800, dynamic_prompt: 100, tool_schema: 50 };
  let release;
  runsApi.attach = async function* (runId) {
    const patch = makePatch(runId, 'running', 1);
    patch.operations[0].item.usage = { input_tokens: 1000, output_tokens: 30, total_tokens: 1030, input_breakdown: inputBreakdown };
    patch.operations[0].item.generation_rate = rate;
    yield patch;
    yield { ...patch, revision: 2 };
    await new Promise(resolve => { release = resolve; });
    const corrected = makePatch(runId, 'running', 3);
    corrected.operations[0].item.usage = { input_tokens: 3000, output_tokens: 1000, total_tokens: 4000, input_breakdown: inputBreakdown };
    yield corrected;
  };
  const manager = new StreamManager();
  const seen = [];
  manager.subscribe(id => seen.push(manager.getConversationStates(id)[0]?.generationRate));
  const task = manager.startStream('conv-1', { content: 'hello' }, 'hello');
  await tick();
  assert.deepEqual(manager.getConversationStates('conv-1')[0].generationRate, rate);
  assert.deepEqual(manager.getConversationStates('conv-1')[0].usage.input_breakdown, inputBreakdown);
  assert.ok(seen.includes(rate), '实时用量更新必须通知订阅者');
  assert.deepEqual(manager.getConversationStates('other'), []);
  release();
  await task;
  const state = manager.getConversationStates('conv-1')[0];
  assert.equal(state.usage.total_tokens, 4000);
  assert.deepEqual(state.usage.input_breakdown, inputBreakdown);
  assert.deepEqual(state.generationRate, rate, '快照重放与最终用量校正不重新计算速度');
  assert.equal(Object.hasOwn(state, 'tokensUsed'), false);
}

async function main() {
  try {
    const { StreamManager } = require(path.join(__dirname, '../src/services/streamManager.ts'));
    await testSnapshotCachedUntilVersionChanges(StreamManager);
    await testUsageAndRateSurviveSnapshotReplay(StreamManager);
    await testStreamStateHasNoDurationField(StreamManager);
    await testSubscribeReceivesConversationId(StreamManager);
    await testForkRunIsVisibleWithoutAutomaticSubscription(StreamManager);
    testTrackRunRegistersSideRunWithoutSubscribing(StreamManager);
    await testParentControlEventDiscoversChildImmediately(StreamManager);
    await testReconcileQueriesOnlyMissingRuns(StreamManager);
    testTrackRunConsumesCanonicalCommandAndWorkflowProjections(StreamManager);
    console.log('streamManager version/no-duration/subscribe tests passed');
  } finally {
    Module._load = originalLoad;
    if (originalWindow === undefined) delete globalThis.window;
    else globalThis.window = originalWindow;
  }
}

main().catch((error) => {
  console.error(error);
  process.exitCode = 1;
});
