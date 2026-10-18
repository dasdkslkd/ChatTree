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

const calls = { start: 0, attach: [], status: [], stop: [] };
globalThis.document = { hidden: false };
let scenario = 'reconnect';
let statusOnlyTerminal;
let signalStopStreamReady;
let releaseStopStream;
let pollDiscoveredRun;
let frozenStatus;
let signalFrozenStreamReady;
let releaseFrozenStream;
let frozenControllerSignal;
let beforeStatusReturn;
let beforeStartReturn;
let timelineRun;
let terminalTimeline;
const messageApi = {
  async startRun() {
    calls.start += 1;
    await beforeStartReturn?.();
    return {
      run_id: 'run-1',
      created: true,
      status: 'running',
      kind: scenario === 'prune' ? 'direct_response' : 'chat',
      anchor_node_id: scenario === 'prune' ? 'source' : null,
      target_node_id: scenario === 'prune' ? 'source' : scenario.startsWith('continuation') ? 'node-1' : null,
    };
  },
};
const runsApi = {
  async get(runId) {
    calls.status.push(runId);
    await beforeStatusReturn?.();
    if (scenario === 'timeline') return { ...timelineRun };
    if (scenario === 'frozen') {
      return { run_id: runId, conversation_id: 'conv-1', kind: 'chat',
        status: frozenStatus, target_node_id: 'node-1', anchor_node_id: 'node-old' };
    }
    if (scenario === 'manual-retry') {
      return { run_id: runId, conversation_id: 'conv-1', kind: 'chat',
        status: 'running', target_node_id: 'node-1', anchor_node_id: 'node-old' };
    }
    if (scenario.startsWith('continuation')) {
      return {
        run_id: runId, conversation_id: 'conv-1', kind: 'chat', status: scenario === 'continuation-active' ? 'running' : 'completed',
        target_node_id: 'node-1', anchor_node_id: 'node-1', created_by_run_id: 'run-1',
      };
    }
    return { run_id: runId, status: 'running' };
  },
  async listConversation() {
    throw new Error('状态校准不应加载整个会话历史');
  },
  async *attach(runId, options = {}) {
    calls.attach.push(runId);
    if (scenario === 'status-only') {
      for (const status of ['running', 'waiting_approval', 'running', statusOnlyTerminal]) {
        yield { type: 'run_updated', run: {
          run_id: runId, conversation_id: 'conv-1', kind: 'chat', status,
          anchor_node_id: 'node-old', target_node_id: 'node-1', created_at: 1,
        } };
      }
      return;
    }
    if (scenario === 'timeline') {
      timelineRun = { ...timelineRun, status: 'completed', timeline: terminalTimeline };
      yield {
        type: 'transcript_patch', conversation_id: 'conv-1', node_id: 'node-1', run_id: runId,
        revision: 2, terminal: true, base_revision: 1,
        operations: [{ op: 'upsert', index: 0, item: { type: 'run_status', run_id: runId, status: 'completed' } }],
      };
      return;
    }
    if (scenario === 'manual-retry') {
      yield {
        type: 'transcript_patch', conversation_id: 'conv-1', node_id: 'node-1',
        revision: 1, run_id: runId, reset: true, base_revision: null,
        operations: [{ op: 'upsert', index: 0, item: {
          id: 'manual-answer', type: 'assistant_answer', run_id: runId,
          node_id: 'node-1', content: '重试完成', status: 'complete',
        } }],
      };
      return;
    }
    if (scenario === 'frozen') {
      if (calls.attach.length === 1) {
        frozenControllerSignal = options.signal;
        yield {
          type: 'transcript_patch', conversation_id: 'conv-1', node_id: 'node-1', revision: 1,
          operations: [{ op: 'upsert', index: 0, item: {
            type: 'assistant_process', run_id: runId, status: 'running', blocks: [],
          } }],
        };
        await new Promise(resolve => { releaseFrozenStream = resolve; signalFrozenStreamReady(); });
        // 已解码但尚未分发的旧片，取消网络请求后仍可能到达消费者。
        yield {
          type: 'transcript_patch', conversation_id: 'conv-1', node_id: 'node-1', revision: 2,
          operations: [{ op: 'upsert', index: 0, item: {
            type: 'assistant_answer', content: '过期片段',
          } }],
        };
      } else {
        yield {
          type: 'transcript_patch', conversation_id: 'conv-1', node_id: 'node-1', revision: 3,
          run_id: runId, reset: true, terminal: true, base_revision: null,
          operations: [
            { op: 'upsert', index: 0, item: { type: 'run_status', run_id: runId, status: frozenStatus } },
            { op: 'upsert', index: 1, item: { type: 'assistant_answer', content: '规范终态正文' } },
          ],
        };
      }
      return;
    }
    if (scenario === 'prune') {
      yield {
        type: 'transcript_patch', conversation_id: 'conv-1', node_id: 'source', revision: 1,
        operations: [{ op: 'upsert', index: 0, item: {
          id: 'prune-summary:summary-1', type: 'prune_summary', run_id: runId, node_id: 'source',
          message_id: 'summary-1', content: '摘要正文', created_at: 1,
          covered_node_ids: [], covered_direct_child_ids: [], coverage_notes: [],
        } }],
      };
      return;
    }
    if (scenario.startsWith('continuation')) {
      if (runId === 'run-1') {
        for (const [childId, kind] of [['run-child', 'chat'], ['run-side', 'subagent']]) {
          yield {
            type: 'run_discovered', source_run_id: runId, record_index: 2,
            run: {
              run_id: childId, conversation_id: 'conv-1', kind, status: 'running',
              anchor_node_id: 'node-1', created_by_run_id: runId,
            },
          };
        }
        await pollDiscoveredRun?.();
        yield {
          type: 'transcript_patch', conversation_id: 'conv-1', node_id: 'node-1', revision: 1,
          operations: [{ op: 'upsert', index: 0, item: {
            id: 'parent-error', type: 'run_status', run_id: runId, status: 'error', message: '超时',
          } }],
        };
      } else {
        if (scenario === 'continuation-active') {
          yield {
            type: 'transcript_patch', conversation_id: 'conv-1', node_id: 'node-1', revision: 2,
            operations: [{ op: 'upsert', index: 0, item: {
              id: 'parent-answer', type: 'assistant_answer', content: '前半段。', status: 'error',
            } }],
          };
        }
        yield {
          type: 'transcript_patch', conversation_id: 'conv-1', node_id: 'node-1', revision: 2,
          operations: [
            { op: 'remove', id: 'parent-error' },
            { op: 'upsert', index: 0, item: {
              id: 'parent-process', type: 'assistant_process', run_id: 'run-1', status: 'error', blocks: [],
            } },
            { op: 'upsert', index: 1, item: {
              id: 'answer', type: 'assistant_answer', content: '前半段。后半段。', status: 'complete',
            } },
          ],
        };
      }
      return;
    }
    if (scenario === 'stop-drain') {
      signalStopStreamReady?.();
      await new Promise((resolve) => { releaseStopStream = resolve; });
      if (options.signal?.aborted) {
        const error = new Error('aborted');
        error.name = 'AbortError';
        throw error;
      }
      yield {
        type: 'transcript_patch',
        conversation_id: 'conv-1',
        node_id: 'node-1',
        revision: 1,
        operations: [{
          op: 'upsert',
          index: 0,
          item: { type: 'run_status', run_id: runId, status: 'stopped' },
        }],
      };
      return;
    }
    if (calls.attach.length === 1) throw new RetryableApiError('stream dropped');
    yield {
      type: 'transcript_patch',
      conversation_id: 'conv-1',
      node_id: 'node-1',
      revision: 1,
      operations: [{
        op: 'upsert',
        index: 0,
        item: { type: 'run_status', run_id: runId, status: 'completed' },
      }],
    };
  },
  async stop(runId) {
    calls.stop.push(runId);
    releaseStopStream?.();
  },
  async retry(runId) {
    return { run_id: runId, created: true, status: 'running', kind: 'chat',
      anchor_node_id: 'node-old', target_node_id: 'node-1' };
  },
};

const originalLoad = Module._load;
const originalWindow = globalThis.window;
Module._load = function loadStub(request, parent, isMain) {
  if (request === '../api/message') return { messageApi };
  if (request === '../api/runs') return { runsApi };
  if (request === '../api/errors') return { ChatTreeApiError: RetryableApiError };
  if (request === '../api/slash') return { slashApi: {} };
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

async function main() {
  try {
    const { StreamManager } = require(path.join(__dirname, '../src/services/streamManager.ts'));
    const manager = new StreamManager();
    const acceptedRuns = [];

    await manager.startStream('conv-1', { content: 'hello' }, 'hello', undefined, undefined, (started) => {
      assert.deepEqual(calls.attach, [], '创建确认先于事件订阅');
      acceptedRuns.push(started.run_id);
      assert.equal(manager.getConversationStates('conv-1')[0].runId, started.run_id);
    });

    assert.equal(calls.start, 1, 'transport reconnect must not resubmit the user message');
    assert.deepEqual(calls.attach, ['run-1', 'run-1']);
    assert.deepEqual(calls.status, ['run-1']);
    assert.equal(manager.getConversationStates('conv-1')[0].status, 'completed');
    assert.deepEqual(acceptedRuns, ['run-1'], '重连与终态均不重复发布创建确认');


    scenario = 'manual-retry';
    calls.attach.length = 0;
    const manualManager = new StreamManager();
    manualManager.trackRun({ run_id: 'run-1', conversation_id: 'conv-1', kind: 'chat',
      status: 'failed', target_node_id: 'node-1', anchor_node_id: 'node-old' });
    await manualManager.retryRun('run-1', async (started) => {
      assert.equal(started.run_id, 'run-1');
      assert.deepEqual(calls.attach, [], '重新获取规范转录后才订阅同编号运行');
    });
    assert.deepEqual(calls.attach, ['run-1']);
    assert.equal(calls.start, 1, '手动重试不重新发送用户消息');
    assert.deepEqual(manualManager.getConversationStates('conv-1').map(run => run.runId), ['run-1']);

    scenario = 'stop-drain';
    calls.attach.length = 0;
    const stopManager = new StreamManager();
    const stopAccepted = [];
    const streamReady = new Promise((resolve) => { signalStopStreamReady = resolve; });
    const finished = new Promise((resolve) => { stopManager.onFinish(resolve); });
    const streaming = stopManager.startStream('conv-1', { content: 'stop me' }, 'stop me', undefined, undefined,
      (started) => stopAccepted.push(started.run_id));
    await streamReady;
    assert.deepEqual(stopAccepted, ['run-1']);
    await stopManager.stopRun('run-1');
    await streaming;
    const finishInfo = await finished;
    assert.deepEqual(stopAccepted, ['run-1'], '停止不会再次发布创建确认');

    assert.deepEqual(calls.stop, ['run-1']);
    assert.equal(stopManager.getConversationStates('conv-1')[0].status, 'stopped');
    assert.deepEqual(
      { status: finishInfo.status, drained: finishInfo.drained },
      { status: 'stopped', drained: true },
    );

    for (const [persistedStatus, expectedStatus] of [['completed', 'completed'], ['failed', 'error'], ['cancelled', 'stopped']]) {
      scenario = 'frozen';
      frozenStatus = 'running';
      calls.attach.length = 0;
      const frozenManager = new StreamManager();
      const observedText = [];
      const completions = [];
      frozenManager.onTranscriptPatch(patch => {
        for (const operation of patch.operations) {
          if (operation.op === 'upsert' && operation.item.type === 'assistant_answer') observedText.push(operation.item.content);
        }
      });
      frozenManager.onFinish(info => completions.push(info));
      const ready = new Promise(resolve => { signalFrozenStreamReady = resolve; });
      const frozenStream = frozenManager.startStream('conv-1', { content: '冻结恢复' }, '冻结恢复');
      await ready;
      assert.equal(await frozenManager.reconcileRuns('conv-1', []), 1);
      assert.equal(calls.attach.length, 1, '运行尚未结束时保留原订阅');
      frozenStatus = persistedStatus;
      assert.equal(await frozenManager.reconcileRuns('conv-1', []), 0);
      assert.deepEqual(calls.attach, ['run-1', 'run-1'], '冻结期间结束后必须读到规范终态');
      assert.equal(frozenControllerSignal.aborted, true, '重新读取前取消旧订阅所有权');
      assert.deepEqual(observedText, ['规范终态正文']);
      releaseFrozenStream();
      await frozenStream;
      assert.deepEqual(observedText, ['规范终态正文'], '失去所有权的旧片不能覆盖终态');
      assert.equal(completions.length, 1, '旧订阅退出不能重复通知终态');
      assert.equal(completions[0].drained, true);
      assert.equal(frozenManager.getConversationStates('conv-1')[0].status, expectedStatus);
      await frozenManager.reconcileRuns('conv-1', []);
      assert.equal(calls.attach.length, 2, '已消费终态后不重复重新订阅');
    }

    scenario = 'frozen';
    frozenStatus = 'running';
    calls.attach.length = 0;
    const racingManager = new StreamManager();
    const racingCompletions = [];
    racingManager.onFinish(info => racingCompletions.push(info));
    const racingReady = new Promise(resolve => { signalFrozenStreamReady = resolve; });
    const racingStream = racingManager.startStream('conv-1', { content: '终态与查询并发' });
    await racingReady;
    frozenStatus = 'completed';
    beforeStatusReturn = async () => { releaseFrozenStream(); await racingStream; };
    await racingManager.reconcileRuns('conv-1', []);
    beforeStatusReturn = null;
    assert.equal(calls.attach.length, 1, '状态查询期间原订阅已经结束时不再重新订阅');
    assert.equal(racingCompletions.length, 1);

    scenario = 'continuation';
    calls.attach.length = 0;
    const continuationManager = new StreamManager();
    const patchedRuns = [];
    continuationManager.onTranscriptPatch((_patch, sourceRun) => patchedRuns.push(sourceRun.runId));
    await continuationManager.startStream('conv-1', { content: '继续' }, '继续');
    assert.deepEqual(calls.attach, ['run-1', 'run-child'], '快速完成的续写必须接收终态投影，旁路子代理不自动订阅');
    assert.deepEqual(patchedRuns, ['run-1', 'run-child'], '父运行先收尾，子运行不能被旧处理记录改认成父运行');
    assert.equal(continuationManager.resolveRunId('run-child'), 'run-child');
    assert.equal(continuationManager.getConversationStates('conv-1').find(run => run.runId === 'run-child').status, 'completed');

    for (const mode of ['continuation', 'continuation-active']) {
      scenario = mode;
      calls.attach.length = 0;
      const pollingManager = new StreamManager();
      const observed = [];
      pollingManager.onTranscriptPatch((_patch, run) => observed.push({ id: run.runId, status: run.status }));
      pollDiscoveredRun = () => pollingManager.resumeStream('run-child');
      await pollingManager.startStream('conv-1', { content: '继续' }, '继续');
      pollDiscoveredRun = null;
      assert.deepEqual(calls.attach, ['run-1', 'run-child'], '活动轮询须等待父流收尾，不能提前消费子运行');
      assert.equal(observed[0].id, 'run-1');
      assert.ok(observed.slice(1).every(run => run.id === 'run-child' && run.status !== 'error'));
      assert.equal(pollingManager.getConversationStates('conv-1').find(run => run.runId === 'run-child').status, 'completed');
    }

    scenario = 'continuation';
    calls.attach.length = 0;
    const concurrentManager = new StreamManager();
    await Promise.all([concurrentManager.resumeStream('run-child'), concurrentManager.resumeStream('run-child')]);
    assert.deepEqual(calls.attach, ['run-child'], '并发发现同一运行时只建立一个订阅');

    const planManager = new StreamManager();
    const planRunIds = [];
    planManager.onTranscriptPatch((_patch, run) => planRunIds.push(run.runId));
    await planManager.startPlanActionStream('conv-1', 'node-1', 'answer', async function* () {
      yield {
        type: 'transcript_patch', conversation_id: 'conv-1', node_id: 'node-1', revision: 1,
        run_id: 'plan-run', base_revision: null, reset: true,
        operations: [{ op: 'upsert', index: 0, item: {
          type: 'assistant_process', run_id: 'plan-run', status: 'complete', blocks: [],
        } }],
      };
    });
    assert.deepEqual(planRunIds, ['plan-run'], '计划动作仍可将临时标识映射到正式运行');
    document.hidden = true;
    let planCompleted = false;
    await planManager.startPlanActionStream('conv-1', 'node-1', 'approve', async function* () {
      yield {
        type: 'transcript_patch', conversation_id: 'conv-1', node_id: 'node-1', revision: 1,
        run_id: 'hidden-plan', reset: true,
        operations: [{ op: 'upsert', index: 0, item: {
          type: 'assistant_answer', run_id: 'hidden-plan', content: '后台执行结果',
        } }],
      };
      planCompleted = true;
    });
    document.hidden = false;
    assert.equal(planCompleted, true, '隐藏不能中断仍由响应驱动的计划操作');
    assert.deepEqual(planRunIds, ['plan-run'], '隐藏的计划操作不将正文分发到页面');
    assert.deepEqual(planManager.getConversationStates('conv-1'), []);

    scenario = 'prune';
    const pruneManager = new StreamManager();
    const summaryRunIds = [];
    const summaryAccepted = [];
    pruneManager.onTranscriptPatch((_patch, run) => summaryRunIds.push(run.runId));
    const generating = pruneManager.startStream('conv-1', { content: '/prune node:source' }, '/prune node:source', 'source', 'source',
      (started) => {
        assert.deepEqual(summaryRunIds, [], '摘要投影前发布规范创建结果');
        assert.equal(started.anchor_node_id, 'source');
        assert.equal(started.target_node_id, 'source');
        summaryAccepted.push(started.run_id);
      });
    const pending = pruneManager.getConversationStates('conv-1')[0];
    assert.equal(pending.pendingUserMessage, null, '摘要别名也不能产生临时用户气泡');
    assert.equal(pending.metadata.slash_command.name, 'prune-summary');
    assert.equal(pending.kind, 'direct_response');
    await generating;
    assert.deepEqual(summaryRunIds, ['run-1']);
    const generated = pruneManager.getConversationStates('conv-1')[0];
    assert.equal(generated.targetNodeId, 'source');
    assert.equal(generated.status, 'completed');
    assert.equal(generated.pendingUserMessage, null);
    assert.deepEqual(summaryAccepted, ['run-1']);

    for (const kind of ['command', 'workflow']) {
      for (const removedDuringRefresh of [false, true]) {
        scenario = 'timeline';
        calls.status.length = 0;
        calls.attach.length = 0;
        const timelineManager = new StreamManager();
        const completions = [];
        timelineManager.onFinish(info => completions.push(info));
        const logs = kind === 'command'
          ? { command_output: { stdout: '完整标准输出\r\n🙂', stderr: '完整标准错误' } }
          : { workflow_logs: [{ message: '完整工作流日志', data: { value: 1 } }], workflow_phases: [] };
        terminalTimeline = { revision: 2, ...logs, run_result: { content: '完成', data: { exit_code: 0 } } };
        timelineRun = { run_id: 'run-logs', conversation_id: 'conv-1', kind, status: 'running',
          anchor_node_id: 'node-1', timeline: { revision: 1 } };
        beforeStatusReturn = () => {
          if (removedDuringRefresh && calls.status.length === 2) timelineManager.cleanupRun('run-logs');
        };
        await timelineManager.resumeStream('run-logs');
        beforeStatusReturn = null;
        const states = timelineManager.getConversationStates('conv-1');
        assert.deepEqual(calls.status, ['run-logs', 'run-logs'], '流结束后应读取完整的终态日志和结果');
        assert.deepEqual(calls.attach, ['run-logs'], '读取终态详情不应建立额外订阅');
        if (removedDuringRefresh) {
          assert.deepEqual(states, [], '详情返回后不能恢复已经移除的运行');
          assert.equal(completions.length, 0);
        } else {
          assert.equal(states[0].status, 'completed');
          assert.deepEqual(states[0].timeline, terminalTimeline);
          assert.equal(completions.length, 1);
        }
      }
    }
    for (const [terminal, expected] of [['completed', 'completed'], ['failed', 'error'], ['cancelled', 'stopped']]) {
      scenario = 'status-only';
      statusOnlyTerminal = terminal;
      const statusManager = new StreamManager();
      const patches = [];
      const finishes = [];
      const cleaned = [];
      statusManager.onTranscriptPatch((patch) => patches.push(patch));
      statusManager.onFinish((finish) => {
        finishes.push(finish);
        statusManager.cleanupIfController(finish.conversationId, finish.controller, finish.runId);
        cleaned.push(statusManager.getConversationStates('conv-1').length);
      });
      await statusManager.startStream('conv-1', { content: '后台任务' });
      assert.deepEqual(patches, [], '状态订阅不构造或分发详细过程');
      assert.equal(finishes.length, 1);
      assert.equal(finishes[0].status, expected);
      assert.equal(finishes[0].drained, false, '恢复页面时需要重新获取正文');
      assert.equal(statusManager.areRunsInactive(['run-1']), true);
      assert.deepEqual(cleaned, [0], '终态通知必须携带当前所有权，以便清理已结束的正文缓存');
    }

    scenario = 'frozen';
    frozenStatus = 'running';
    calls.attach.length = 0;
    const lateResumeManager = new StreamManager();
    const lateResumeOwner = new AbortController();
    beforeStatusReturn = () => lateResumeOwner.abort();
    await lateResumeManager.resumeStream('late-resume', lateResumeOwner.signal);
    beforeStatusReturn = null;
    assert.deepEqual(calls.attach, [], '切换期间返回的状态请求不能重新占用流连接');

    const lateStartManager = new StreamManager();
    const lateStartOwner = new AbortController();
    const lateFinishes = [];
    lateStartManager.onFinish(info => lateFinishes.push(info));
    beforeStartReturn = () => lateStartOwner.abort();
    const accepted = await lateStartManager.startStream('conv-1', { content: '切换时发送' }, null,
      undefined, undefined, undefined, lateStartOwner.signal);
    beforeStartReturn = null;
    assert.equal(accepted.run_id, 'run-1', '切换不取消已经提交的主运行');
    assert.equal(lateStartManager.getConversationStates('conv-1')[0].status, 'streaming');
    assert.equal(lateStartManager.getConversationStates('conv-1')[0].abortController, null);
    assert.deepEqual(calls.attach, []);
    assert.deepEqual(lateFinishes, [], '释放传输订阅不能冒充运行终态');
    const activeOwner = new AbortController();
    const activeReady = new Promise(resolve => { signalFrozenStreamReady = resolve; });
    const activeSubscription = lateStartManager.resumeStream('run-1', activeOwner.signal);
    await activeReady;
    activeOwner.abort();
    assert.equal(frozenControllerSignal.aborted, true, '切换立即释放已经建立的连接');
    releaseFrozenStream();
    await activeSubscription;
    assert.deepEqual(lateFinishes, []);
    frozenStatus = 'completed';
    await lateStartManager.reconcileRuns('conv-1', []);
    assert.equal(lateFinishes.length, 1, '后台终态校准仍触发完成回调，供队列接续');

    const deletedManager = new StreamManager();
    deletedManager.trackRun({ run_id: 'deleted-run', conversation_id: 'conv-1', kind: 'chat', status: 'running' });
    beforeStatusReturn = () => {
      throw Object.assign(new RetryableApiError('运行已随对话删除'), { status: 404, retryable: false });
    };
    assert.equal(await deletedManager.reconcileRuns('conv-1', []), 0);
    beforeStatusReturn = null;
    assert.deepEqual(deletedManager.getConversationStates('conv-1'), [], '删除对话后移除失效订阅记录');

    console.log('streamManager resume tests passed');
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
