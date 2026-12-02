const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const ts = require('typescript');
const { test } = require('node:test');
const { startTransition } = require('react');

require.extensions['.ts'] = function loadTs(module, filename) {
  module._compile(ts.transpileModule(fs.readFileSync(filename, 'utf8'), {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
    fileName: filename,
  }).outputText, filename);
};
const { applyTranscriptPatch, stateFromTranscriptSnapshot, mergeTranscriptPage } = require('../src/utils/transcriptItems.ts');
const { shouldPatchRunIntoMainConversation, isPruneSummaryRun, getBranchNodeIds } = require('../src/utils/runVisibility.ts');
const source = ts.createSourceFile('MainPage.tsx', fs.readFileSync(
  path.join(__dirname, '../src/pages/MainPage.tsx'), 'utf8',
), ts.ScriptTarget.Latest, true, ts.ScriptKind.TSX);

test('手动重试先刷新规范转录再接收同编号流', async () => {
  const calls = [];
  let transcript = stateFromTranscriptSnapshot({
    conversation_id: 'conv-1', node_id: 'node-1', revision: 0,
    run_revisions: { 'run-1': null },
    items: [{ id: 'error', type: 'run_status', conversation_id: 'conv-1', node_id: 'node-1', run_id: 'run-1', status: 'error' }],
  });
  const resumedPatch = {
    type: 'transcript_patch', conversation_id: 'conv-1', node_id: 'node-1', run_id: 'run-1',
    revision: 4, base_revision: 3, reset: false,
    operations: [{ op: 'upsert', index: 0, item: {
      id: 'answer', type: 'assistant_answer', conversation_id: 'conv-1', node_id: 'node-1', content: '重试完成',
    } }],
  };
  assert.equal(applyTranscriptPatch(transcript, resumedPatch).status, 'ignored');
  const transcriptStateRef = { current: transcript };
  const retry = loadHook('useCallback', 'streamManager.retryRun(', {
    conversationSubscriptionRef: { current: null },
    transcriptStateRef,
    streamManager: {
      async retryRun(runId, onStarted) {
        calls.push(`retry:${runId}`);
        await onStarted({ conversation_id: 'conv-1', run_id: runId });
        const result = applyTranscriptPatch(transcript, resumedPatch);
        calls.push(`attach:${result.status}`);
        transcript = result.state;
      },
    },
    transcriptRequestCoordinatorRef: { current: { cancelActive: () => calls.push('cancel') } },
    refreshVisibleTranscriptSnapshot: async (conversationId) => {
      calls.push(`snapshot:${conversationId}`);
      transcript = mergeTranscriptPage(transcriptStateRef.current, {
        conversation_id: conversationId, node_id: 'node-1', revision: 3,
        run_revisions: { 'run-1': 3 }, items: [],
        node_ids: ['node-1'], branch_node_ids: ['node-1'], next_cursor: null,
      }, false);
    },
  });
  await retry({ type: 'run_status', run_id: 'run-1', conversation_id: 'conv-1' });
  assert.deepEqual(calls, ['retry:run-1', 'cancel', 'snapshot:conv-1', 'attach:applied']);
  assert.equal(transcript.items[0].content, '重试完成');
});

// 执行页面真实的回调与订阅副作用，仅替换界面与网络边界，不复制生产分支逻辑。
function loadHook(hook, marker, bindings, hookSource = source) {
  const callbacks = [];
  function visit(node) {
    if (ts.isCallExpression(node) && node.expression.getText(hookSource) === hook
      && node.arguments[0].getText(hookSource).includes(marker)) callbacks.push(node.arguments[0]);
    ts.forEachChild(node, visit);
  }
  visit(hookSource);
  assert.equal(callbacks.length, 1);
  const compiled = ts.transpileModule(`const callback = ${callbacks[0].getText(hookSource)};`, {
    compilerOptions: { target: ts.ScriptTarget.ES2022 },
  }).outputText;
  return new Function(...Object.keys(bindings), `${compiled}; return callback;`)(...Object.values(bindings));
}

test('侧边通知唤起的快速回复按已保存的分支显示，不覆盖期间的手动切换', async () => {
  const sidebarSource = ts.createSourceFile('SidebarConversation.tsx', fs.readFileSync(
    path.join(__dirname, '../src/components/SidebarConversation.tsx'), 'utf8',
  ), ts.ScriptTarget.Latest, true, ts.ScriptKind.TSX);
  for (const switchDuringLoad of [false, true]) {
    let selected = 'previous';
    const onPatch = loadHook('streamManager.onTranscriptPatch', 'loadTree(', {
      sidebarRef: { current: { id: 'side' } }, supervised: false, seenNotifications: new Set(),
      transcriptRef: { current: {} }, applyTranscriptPatch: () => ({ status: 'ignored' }),
      parentConversationId: 'main', mounted: true,
      useConversationStore: { getState: () => ({ currentConversation: { id: 'main' }, currentNodeId: selected,
        treeData: { current_node_id: 'reply', nodes: [{ id: 'reply', parent_id: 'previous' }] }, loadTree: async () => { if (switchDuringLoad) selected = 'other'; },
        setCurrentNodeIdLocal: id => { selected = id; },
      }) },
    }, sidebarSource);
    await onPatch({ conversation_id: 'side', operations: [{ op: 'upsert', item: {
      type: 'assistant_process', blocks: [
        { type: 'tool_call', tool_name: 'notify_main_conversation', status: 'complete', tool_result_id: 'receipt' },
      ],
    } }] });
    assert.equal(selected, switchDuringLoad ? 'other' : 'reply');
  }
});

test('侧边对话连续多轮流式更新和终态刷新保持历史顺序', () => {
  const sidebarSource = ts.createSourceFile('SidebarConversation.tsx', fs.readFileSync(
    path.join(__dirname, '../src/components/SidebarConversation.tsx'), 'utf8',
  ), ts.ScriptTarget.Latest, true, ts.ScriptKind.TSX);
  const sidebarRef = { current: { id: 'sidebar', current_node_id: 'root' } };
  const transcriptRef = { current: stateFromTranscriptSnapshot({
    conversation_id: 'sidebar', node_id: 'root', revision: 0, run_revisions: {}, items: [],
  }) };
  const onPatch = loadHook('streamManager.onTranscriptPatch', 'applyTranscriptPatch(', {
    supervised: false, sidebarRef, transcriptRef, applyTranscriptPatch, startTransition, flushFrame: null,
    requestAnimationFrame: () => 1, setTranscript() {},
    coordinator: { request() { assert.fail('连续增量不应重新请求历史'); } },
  }, sidebarSource);
  const branch = ['root'];
  const expected = [];
  for (let turn = 1; turn <= 4; turn += 1) {
    const node = `turn-${turn}`, run = `run-${turn}`;
    branch.push(node);
    sidebarRef.current.current_node_id = node;
    const user = { id: `user-${turn}`, type: 'user_message', node_id: node };
    const process = { id: `process-${turn}`, type: 'assistant_process', node_id: node, run_id: run,
      blocks: [{ id: 'text', type: 'content', content: '开头', streaming: true }] };
    const page = { conversation_id: 'sidebar', node_id: node, revision: 1, run_revisions: { [run]: 1 },
      node_ids: [node], branch_node_ids: [...branch], next_cursor: node, items: [user, process] };
    transcriptRef.current = mergeTranscriptPage(transcriptRef.current, page, false);
    const windowNodes = [...transcriptRef.current.window.nodeIds];
    const patch = { conversation_id: 'sidebar', node_id: node, run_id: run, revision: 2, base_revision: 1,
      reset: false, operations: [{ op: 'append_text', id: process.id, block_id: 'text', text: '继续' }] };
    onPatch(patch);
    assert.deepEqual(transcriptRef.current.items.map(item => item.id), [...expected, user.id, process.id]);
    assert.deepEqual(transcriptRef.current.window.nodeIds, windowNodes, '合并不能反转历史分页窗口');
    transcriptRef.current = mergeTranscriptPage(transcriptRef.current, page, false);
    assert.equal(transcriptRef.current.items.at(-1).blocks[0].content, '开头继续', '晚到快照保留实时内容');
    const answer = { id: `answer-${turn}`, type: 'assistant_answer', node_id: node, content: '完成' };
    onPatch({ ...patch, revision: 3, base_revision: null, reset: true, terminal: true,
      operations: [{ op: 'upsert', index: 0, item: user }, { op: 'upsert', index: 1, item: answer }] });
    expected.push(user.id, answer.id);
    assert.deepEqual(transcriptRef.current.items.map(item => item.id), expected);
    transcriptRef.current = mergeTranscriptPage(transcriptRef.current, page, false);
    assert.deepEqual(transcriptRef.current.items.map(item => item.id), expected, '结束后旧快照不能改动顺序');
  }
});

test('自动复核的新侧栏节点先切换读取目标，再校准最新历史', () => {
  const sidebarSource = ts.createSourceFile('SidebarConversation.tsx', fs.readFileSync(
    path.join(__dirname, '../src/components/SidebarConversation.tsx'), 'utf8',
  ), ts.ScriptTarget.Latest, true, ts.ScriptKind.TSX);
  const sidebarRef = { current: { id: 'supervisor', current_node_id: 'old-tip' } };
  const requests = [];
  const onPatch = loadHook('streamManager.onTranscriptPatch', 'applyTranscriptPatch(', {
    supervised: true, sidebarRef, setSidebar() {},
    coordinator: { request(target) { requests.push(target); } },
  }, sidebarSource);
  onPatch({ conversation_id: 'supervisor', node_id: 'review-tip' });
  assert.equal(sidebarRef.current.current_node_id, 'review-tip');
  assert.deepEqual(requests, [{ conversationId: 'supervisor', tipNodeId: 'review-tip' }]);
});

function harness(run, tip = 'node-old') {
  let patchListener;
  let finishListener;
  let frame;
  let acceptStart;
  let endStart;
  const accepted = new Promise((resolve) => { acceptStart = resolve; });
  const ended = new Promise((resolve) => { endStart = resolve; });
  const requests = [];
  const queued = [];
  const cleaned = [];
  const snapshots = [];
  const renders = [];
  const store = {
    currentConversation: { id: 'conv-1' }, currentNodeId: tip, treeData: null,
    setCurrentNodeIdLocal(nodeId) { this.currentNodeId = nodeId; },
    async loadTree() {},
  };
  const transcriptStateRef = { current: stateFromTranscriptSnapshot({
    conversation_id: 'conv-1', node_id: tip, revision: 0, run_revisions: { [run.runId]: 0 }, items: [],
  }) };
  const bindings = {
    startTransition,
    conversationSubscriptionRef: { current: { conversationId: 'conv-1', controller: new AbortController() } },
    document: { hidden: false },
    streamManager: {
      async startStream(_convId, _request, _pending, _requestNodeId, _anchorNodeId, onStarted) {
        const response = await accepted;
        onStarted?.(response);
        await ended;
        return response;
      },
      onTranscriptPatch(listener) { patchListener = listener; return () => {}; },
      onFinish(listener) { finishListener = listener; return () => {}; },
      getConversationStates: () => [run], cleanupIfController(...args) { cleaned.push(args); },
    },
    getCurrentVisibleTranscriptTip: () => ({ conversationId: store.currentConversation.id, tipNodeId: store.currentNodeId }),
    useConversationStore: { getState: () => store, setState: (update) => Object.assign(store, update) },
    currentConversationIdRef: { current: 'conv-1' },
    transcriptStateRef, shouldPatchRunIntoMainConversation, isPruneSummaryRun, getBranchNodeIds, applyTranscriptPatch,
    shouldRenderRunDraft: () => false,
    setRenderedTranscript(state) { renders.push(state.items); },
    requestAnimationFrame(callback) { frame = callback; return 1; },
    cancelAnimationFrame() { frame = null; },
    async loadTranscriptSnapshot(conversationId, nodeId) {
      snapshots.push(nodeId);
      transcriptStateRef.current = stateFromTranscriptSnapshot({
        conversation_id: conversationId, node_id: nodeId, revision: 1,
        run_revisions: { [run.runId]: 1 },
        items: [{ id: 'compact', type: 'compact', node_id: 'node-compact' }],
      });
    },
    async scheduleConversationSync(conversationId, request) {
      requests.push({ conversationId, ...request });
      if (request.include.includes('transcript')) await bindings.loadTranscriptSnapshot(conversationId, store.currentNodeId);
    },
    async refreshTaskNotifications() {}, async sendNextQueuedMessage(id) { queued.push(id); },
  };
  bindings.scheduleConversationSyncRef = { current: bindings.scheduleConversationSync };
  const dispose = loadHook('useEffect', 'streamManager.onTranscriptPatch(', bindings)();
  loadHook('useEffect', "reason: 'stream-finished-task-state'", bindings)();
  const startStreaming = loadHook('useCallback', 'streamManager.startStream(', bindings);
  return {
    store, requests, snapshots, renders, transcriptStateRef, dispose,
    document: bindings.document, queued, cleaned,
    acceptStart, endStart,
    start: (request) => startStreaming('conv-1', request, request.content, undefined, tip),
    patch: (patch) => patchListener({
      run_id: run.runId, base_revision: patch.revision - 1, reset: false, ...patch,
    }, run),
    flush: async () => {
      await new Promise(setImmediate);
      const callback = frame;
      frame = null;
      callback?.();
      await new Promise(setImmediate);
    },
    finish: (overrides = {}) => finishListener({
      conversationId: 'conv-1', runId: run.runId, drained: true,
      nodeId: run.nodeId, targetNodeId: run.targetNodeId, controller: null, ...overrides,
    }),
  };
}

test('隐藏时丢弃详细过程，排队由后端执行，界面只跟随原分支', async () => {
  for (const tip of ['node-old', 'sibling', null]) {
    const app = harness({ runId: 'chat', kind: 'chat', anchorNodeId: tip === null ? null : 'node-old', targetNodeId: 'node-new' }, tip);
    app.document.hidden = true;
    app.patch(landedPatch(tip));
    await app.flush();
    assert.deepEqual(app.renders, []);
    assert.deepEqual(app.snapshots, []);
    await app.finish();
    assert.deepEqual(app.requests, [], '隐藏期间结束任务不拉取详细内容');
    assert.deepEqual(app.queued, [], '页面完成回调不再自行发送排队消息');
    assert.equal(app.cleaned.length, 1);
    assert.equal(app.store.currentNodeId, tip === 'sibling' ? 'sibling' : 'node-new');
  }
});

test('隐藏时取消历史请求，恢复时通过现有同步入口补齐页面', async () => {
  const events = [];
  let handleVisibility;
  const visibility = {
    hidden: false,
    addEventListener(_type, callback) { handleVisibility = callback; },
    removeEventListener() {},
  };
  const dispose = loadHook('useEffect', 'const syncBackendActiveStreams', {
    activeStreamSyncRef: { current: () => {} },
    document: visibility,
    window: { clearTimeout() {} },
    currentConversationIdRef: { current: 'conv-1' },
    streamManager: {
      isStreaming: () => false,
      reconcileRuns: async () => 0,
      onFinish: () => () => {},
      subscribe: () => () => {},
      getConversationStates: () => [],
      getStreamingConversationIds: () => [],
    },
    messageApi: { getAllActiveStreams: async () => [] },
    getActiveStreamPollingDelay: () => null,
    shouldStartActiveStreamPolling: () => false,
    refreshTaskNotifications() {},
    setBackendActiveStreamConversationCounts() {},
    setIsPageVisible(value) { events.push(['visible', value]); },
    transcriptRequestCoordinatorRef: { current: { cancelActive() { events.push(['cancel']); } } },
    async scheduleConversationSync(id, request) { events.push(['sync', id, request.include]); },
  })();
  await new Promise(setImmediate);
  visibility.hidden = true;
  handleVisibility();
  assert.deepEqual(events, [['visible', false], ['cancel']]);
  visibility.hidden = false;
  handleVisibility();
  assert.deepEqual(events.slice(2), [
    ['visible', true], ['sync', 'conv-1', ['conversations', 'tree', 'transcript', 'taskState']],
  ]);
  await new Promise(setImmediate);
  dispose();
});

function landedPatch(parentNodeId) {
  return {
    type: 'transcript_patch', conversation_id: 'conv-1', node_id: 'node-new', revision: 1,
    operations: [{ op: 'upsert', index: 1, item: {
      id: 'new-user', type: 'user_message', node_id: 'node-new', parent_node_id: parentNodeId, content: '继续',
    } }],
  };
}

test('后台派发没有可见用户消息时，按运行锚点和目标推进当前分支', async () => {
  for (const [tip, target, follows] of [
    ['node-old', 'node-new', true], ['sibling', 'node-new', false], ['node-old', 'other-target', false],
  ]) {
    const app = harness({ runId: 'chat', kind: 'chat', anchorNodeId: 'node-old', targetNodeId: target }, tip);
    const process = { id: 'process', type: 'assistant_process', node_id: 'node-new', run_id: 'chat', blocks: [] };
    app.patch({
      type: 'transcript_patch', conversation_id: 'conv-1', node_id: 'node-new', revision: 2,
      base_revision: null, reset: true, operations: [{ op: 'upsert', index: 0, item: process }],
    });
    await app.flush();
    assert.equal(app.store.currentNodeId, follows ? 'node-new' : tip);
    assert.deepEqual(app.snapshots, follows ? ['node-new'] : []);
    assert.equal(app.transcriptStateRef.current.items.some(item => item.id === 'process'), follows);
  }
});

test('动画帧暂停时持续归并一万条文字追加，恢复后只绘制完整状态', async () => {
  const app = harness({ runId: 'chat', kind: 'chat', targetNodeId: 'leaf' }, 'leaf');
  app.patch({
    type: 'transcript_patch', conversation_id: 'conv-1', node_id: 'leaf', revision: 1,
    operations: [{ op: 'upsert', index: 0, item: {
      id: 'process', type: 'assistant_process', node_id: 'leaf',
      blocks: [{ id: 'text', type: 'content', content: '', streaming: true }],
    } }],
  });
  for (let revision = 2; revision <= 10_001; revision += 1) {
    app.patch({
      type: 'transcript_patch', conversation_id: 'conv-1', node_id: 'leaf', revision,
      operations: [{ op: 'append_text', id: 'process', block_id: 'text', text: '\n😀片段' }],
    });
  }
  assert.equal(app.transcriptStateRef.current.revision, 10_001);
  assert.equal(app.transcriptStateRef.current.items.length, 1);
  assert.equal(app.transcriptStateRef.current.items[0].blocks[0].content, '\n😀片段'.repeat(10_000));
  assert.deepEqual(app.renders, []);
  assert.deepEqual(app.requests, []);

  await app.flush();
  assert.equal(app.renders.length, 1);
  assert.equal(app.renders[0], app.transcriptStateRef.current.items);
  await app.flush();
  assert.equal(app.renders.length, 1);
});

test('暂停绘制期间按序保留不同项更新，重复补丁不影响状态', async () => {
  const app = harness({ runId: 'chat', kind: 'chat', targetNodeId: 'leaf' }, 'leaf');
  const first = {
    type: 'transcript_patch', conversation_id: 'conv-1', node_id: 'leaf', revision: 1,
    operations: [{ op: 'upsert', index: 0, item: {
      id: 'first', type: 'assistant_answer', node_id: 'leaf', content: '第一项',
    } }],
  };
  app.patch(first);
  app.patch({ ...first, revision: 2, operations: [{ op: 'upsert', index: 1, item: {
    id: 'second', type: 'assistant_answer', node_id: 'leaf', content: '第二项',
  } }] });
  app.patch({ ...first, revision: 3, operations: [{ op: 'remove', id: 'first' }] });
  app.patch(first);
  assert.equal(app.transcriptStateRef.current.revision, 3);
  assert.deepEqual(app.transcriptStateRef.current.items.map(item => item.id), ['second']);
  assert.deepEqual(app.requests, []);
  await app.flush();
  assert.deepEqual(app.renders.map(items => items.map(item => item.id)), [['second']]);

  app.patch({ ...first, revision: 4, operations: [{ op: 'remove', id: 'second' }] });
  await app.flush();
  assert.deepEqual(app.renders[1], []);
  app.patch({ ...first, revision: 5 });
  app.dispose();
  await app.flush();
  assert.equal(app.renders.length, 2, '卸载后取消尚未提交的绘制');
});

test('暂停绘制期间切换到新快照，恢复时不提交旧分支状态', async () => {
  const app = harness({ runId: 'chat', kind: 'chat', targetNodeId: 'leaf' }, 'leaf');
  app.patch({
    type: 'transcript_patch', conversation_id: 'conv-1', node_id: 'leaf', revision: 1,
    operations: [{ op: 'upsert', index: 0, item: {
      id: 'old-answer', type: 'assistant_answer', node_id: 'leaf', content: '旧分支',
    } }],
  });
  app.store.currentNodeId = 'other';
  const snapshot = stateFromTranscriptSnapshot({
    conversation_id: 'conv-1', node_id: 'other', revision: 20,
    run_revisions: { other: 20 },
    items: [{ id: 'new-answer', type: 'assistant_answer', node_id: 'other', content: '新分支' }],
  });
  app.transcriptStateRef.current = snapshot;
  await app.flush();
  assert.equal(app.transcriptStateRef.current, snapshot);
  assert.deepEqual(app.renders, [snapshot.items]);
  assert.deepEqual(app.requests, []);
});

test('动画帧暂停时修订号缺口立即校准，后续补丁继续归并', async () => {
  const app = harness({ runId: 'chat', kind: 'chat', targetNodeId: 'leaf' }, 'leaf');
  const patch = {
    type: 'transcript_patch', conversation_id: 'conv-1', node_id: 'leaf', revision: 2,
    operations: [{ op: 'upsert', index: 1, item: {
      id: 'answer', type: 'assistant_answer', node_id: 'leaf', content: '恢复更新',
    } }],
  };
  app.patch(patch);
  assert.equal(app.requests.length, 1);
  assert.equal(app.requests[0].reason, 'transcript-patch-calibration');
  assert.deepEqual(app.snapshots, ['leaf']);
  app.patch(patch);
  assert.equal(app.transcriptStateRef.current.revision, 2);
  await app.flush();
  assert.deepEqual(app.renders[0].map(item => item.id), ['compact', 'answer']);
});

test('压缩重挂后，仍跟随从当前节点发起的消息并读取完整祖先链', async () => {
  const app = harness({ runId: 'chat', kind: 'chat', anchorNodeId: 'node-old', targetNodeId: 'node-new' });
  app.patch(landedPatch('node-compact'));
  await app.flush();
  assert.equal(app.store.currentNodeId, 'node-new');
  assert.deepEqual(app.snapshots, ['node-new']);
  assert.equal(app.transcriptStateRef.current.items[0].id, 'compact');
});

test('用户已切到其他分支时，压缩完成不能抢回焦点', async () => {
  const app = harness({ runId: 'chat', kind: 'chat', anchorNodeId: 'node-old', targetNodeId: 'node-new' }, 'node-other');
  app.patch(landedPatch('node-compact'));
  await app.flush();
  assert.equal(app.store.currentNodeId, 'node-other');
  assert.deepEqual(app.snapshots, []);
});

test('祖先摘要通过节点增量更新，不重载历史、不抢回焦点', async () => {
  const app = harness({
    runId: 'prune', kind: 'direct_response', anchorNodeId: 'root', targetNodeId: 'root', nodeId: 'root',
    metadata: { slash_command: { name: 'prune-summary' } },
  }, 'leaf');
  app.store.treeData = { nodes: [{ id: 'root', parent_id: null }, { id: 'leaf', parent_id: 'root' }] };
  app.transcriptStateRef.current.items = [{ id: 'leaf-answer', type: 'assistant_answer', node_id: 'leaf' }];
  app.patch({
    type: 'transcript_patch', conversation_id: 'conv-1', node_id: 'root', revision: 17,
    base_revision: null, reset: true,
    operations: [{ op: 'upsert', index: 0, item: { id: 'summary', type: 'prune_summary', node_id: 'root', run_id: 'prune' } }],
  });
  await app.flush();
  await app.finish();
  assert.deepEqual(app.snapshots, []);
  assert.deepEqual(app.transcriptStateRef.current.items.map((item) => item.id), ['summary', 'leaf-answer']);
  assert.equal(app.store.currentNodeId, 'leaf');
});

test('普通流正常结束、不写节点的命令和旁路子代理不触发主对话快照', async () => {
  for (const [kind, targetNodeId] of [['chat', 'leaf'], ['direct_response', null], ['subagent', 'side-node']]) {
    const app = harness({ runId: 'run', kind, targetNodeId, nodeId: targetNodeId }, 'leaf');
    await app.finish();
    assert.deepEqual(app.snapshots, [], kind);
  }
});

test('其他对话的摘要完成不重载当前对话', async () => {
  const app = harness({ runId: 'prune', kind: 'direct_response', targetNodeId: 'root', nodeId: 'root' }, 'leaf');
  await app.finish({ conversationId: 'conv-other' });
  assert.deepEqual(app.snapshots, []);
});

test('摘要快照中的原用户消息不是新节点，不能把焦点从祖先或兄弟拉回', async () => {
  for (const tip of ['root', 'sibling']) {
    const app = harness({
      runId: 'prune', kind: 'direct_response', anchorNodeId: 'node-new', targetNodeId: 'node-new',
      metadata: { slash_command: { name: 'prune-summary' } },
    }, tip);
    app.store.treeData = { nodes: [
      { id: 'root', parent_id: null },
      { id: 'node-new', parent_id: 'root' },
      { id: 'sibling', parent_id: 'root' },
    ] };
    app.patch(landedPatch('root'));
    await app.flush();
    assert.equal(app.store.currentNodeId, tip);
    assert.deepEqual(app.snapshots, []);
    assert.deepEqual(app.transcriptStateRef.current.items, []);
  }
});

for (const [status, label] of [['completed', '成功'], ['error', '失败'], ['stopped', '停止']]) {
  test(`消息入口的摘要${label}后不覆盖用户的新选择，也不重载历史`, async () => {
    const app = harness({
      runId: 'prune', kind: 'direct_response', nodeId: 'source', targetNodeId: 'source',
      metadata: { slash_command: { name: 'prune-summary' } },
    }, 'leaf');
    const streaming = app.start({ content: '/prune-summary node:source', focus_new_node: true });
    app.acceptStart({
      run_id: 'prune', kind: 'direct_response', status: 'running',
      anchor_node_id: 'source', target_node_id: 'source',
    });
    await app.flush();
    assert.equal(app.store.currentNodeId, 'leaf', '摘要只更新已有节点，创建确认也不跳转');
    app.store.currentNodeId = 'root';
    await app.finish({ status });
    app.endStart();
    await streaming;
    assert.equal(app.store.currentNodeId, 'root');
    assert.deepEqual(app.snapshots, []);
  });
}

for (const [kind, label] of [['subagent', '后台分叉'], ['workflow', '工作流']]) {
  test(`${label}的新锚点在创建确认时跟随，运行结束不再次定位`, async () => {
    const app = harness({ runId: 'side', kind, targetNodeId: null }, 'parent');
    const streaming = app.start({ content: '/fork 任务', focus_new_node: true });
    app.acceptStart({
      run_id: 'side', kind, status: 'running', anchor_node_id: 'new-anchor', target_node_id: null,
    });
    await app.flush();
    assert.equal(app.store.currentNodeId, 'new-anchor');
    assert.ok(app.requests.some((request) => request.include.includes('tree')));
    app.store.currentNodeId = 'other';
    app.endStart();
    await streaming;
    assert.equal(app.store.currentNodeId, 'other');
    assert.deepEqual(app.snapshots, [], '节点变更复用现有历史加载副作用，不额外请求快照');
  });
}

test('创建确认较晚或明确不聚焦时，不覆盖节点或对话选择', async () => {
  for (const mode of ['other-node', 'other-conversation', 'no-focus']) {
    const app = harness({ runId: 'fork', kind: 'subagent', targetNodeId: null }, 'parent');
    const streaming = app.start({ content: '/fork 任务', focus_new_node: mode !== 'no-focus' });
    if (mode === 'other-node') app.store.currentNodeId = 'other';
    if (mode === 'other-conversation') app.store.currentConversation = { id: 'conv-other' };
    const selected = app.store.currentNodeId;
    app.acceptStart({
      run_id: 'fork', kind: 'subagent', status: 'running', anchor_node_id: 'new-anchor', target_node_id: null,
    });
    await app.flush();
    app.endStart();
    await streaming;
    assert.equal(app.store.currentNodeId, selected, mode);
    assert.deepEqual(app.snapshots, [], mode);
  }
});

test('离开对话或清空节点选择时取消等待中的历史校准', () => {
  for (const currentConversation of [null, { id: 'conv-1' }]) {
    let cancelled = 0;
    const transcriptStateRef = { current: {} };
    const loadTranscriptSnapshot = loadHook('useCallback', 'setRenderedTranscript(null);', {
      transcriptRequestCoordinatorRef: { current: { cancelActive() { cancelled += 1; } } },
      transcriptStateRef,
      setRenderedTranscript() {}, setRequestError() {}, setRequestLoading() {},
    });
    loadHook('useEffect', 'const transcriptState = transcriptStateRef.current;', {
      currentConversation, selectedBranchTipId: null, transcriptStateRef, loadTranscriptSnapshot,
    })();
    assert.equal(cancelled, 1);
  }
});

test('新建或切换对话先清除旧目标与排队，再读取所选对话状态', () => {
  for (const currentConversation of [null, { id: 'conv-new' }]) {
    const state = { task: 'old-task', goal: 'old-goal', queue: ['old-message'], editor: true };
    const reads = [];
    loadHook('useEffect', 'const unsubscribe = taskStateCoordinator.subscribe', {
      currentConversation,
      setActiveTask(value) { state.task = value; },
      setGoal(value) { state.goal = value; },
      setQueuedMessages(value) { state.queue = value; },
      setGoalEditorOpen(value) { state.editor = value; },
      taskStateCoordinator: {
        subscribe() { return () => {}; },
        async refresh(id) { reads.push(id); },
      },
      applyTaskStateSnapshot() {},
    })();
    assert.deepEqual(state, { task: null, goal: null, queue: [], editor: false });
    assert.deepEqual(reads, currentConversation ? ['conv-new'] : []);
  }
});

test('树和大纲跳转先补页，目标进入窗口后再定位', () => {
  const calls = [];
  const bindings = {
    pendingScrollNodeId: 'ancestor', selectedBranchTipId: 'tip', chatViewMode: 'chat',
    transcriptLoading: false, historyElement: {}, transcriptHasOlder: true, transcriptError: null,
    transcriptStateRef: { current: { nodeId: 'tip', window: { nodeIds: ['tip'] } } },
    loadOlderTranscript() { calls.push('load'); }, autoScrollRef: { current: true },
    historyListRef: { current: { scrollToNode(id) { calls.push(id); } } },
    clearPendingScroll() { calls.push('clear'); },
  };
  const jump = loadHook('useEffect', 'state.window?.nodeIds.includes(pendingScrollNodeId)', bindings);
  jump();
  assert.deepEqual(calls, ['load']);
  bindings.transcriptStateRef.current.window.nodeIds.unshift('ancestor');
  jump();
  assert.deepEqual(calls, ['load', 'ancestor', 'clear']);
  assert.equal(bindings.autoScrollRef.current, false);
});

test('恢复位置时仅补齐目标节点，已加载的折叠内容不会导致继续加载全部历史', () => {
  const calls = [];
  const bindings = {
    currentConversation: { id: 'conv-1' }, pendingScrollId: { current: 'conv-1' },
    transcriptLoading: false, historyElement: {}, transcriptHasOlder: true, transcriptError: null,
    transcriptStateRef: { current: { conversationId: 'conv-1', window: { nodeIds: ['tip'] } } },
    scrollPositions: { 'conv-1': { id: 'hidden-block', nodeId: 'ancestor', offset: 10 } },
    historyListRef: { current: { scrollToAnchor() { return false; }, scrollToNode(id) { calls.push(id); } } },
    loadOlderTranscript() { calls.push('load'); }, autoScrollRef: { current: true }, scrollToBottom() {},
  };
  const restore = loadHook('useLayoutEffect', 'const anchor = scrollPositions[conversationId];', bindings);
  restore();
  assert.deepEqual(calls, ['load']);
  assert.equal(bindings.pendingScrollId.current, 'conv-1');
  bindings.transcriptStateRef.current.window.nodeIds.unshift('ancestor');
  restore();
  assert.deepEqual(calls, ['load', 'ancestor']);
  assert.equal(bindings.pendingScrollId.current, null);
  assert.equal(bindings.autoScrollRef.current, false);
});
