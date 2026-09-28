const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const ts = require('typescript');

require.extensions['.ts'] = function loadTs(module, filename) {
  const source = fs.readFileSync(filename, 'utf8');
  const output = ts.transpileModule(source, {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
    fileName: filename,
  }).outputText;
  module._compile(output, filename);
};

const {
  applyTranscriptPatch,
  stateFromTranscriptSnapshot,
} = require(path.join(__dirname, '../src/utils/transcriptItems.ts'));

function testTargetMismatchNeedsSnapshot() {
  const state = stateFromTranscriptSnapshot({
    conversation_id: 'conv-1',
    node_id: 'node-1',
    revision: 1,
    run_revisions: { run: 1 },
    items: [],
  });

  const result = applyTranscriptPatch(state, {
    type: 'transcript_patch',
    conversation_id: 'conv-1',
    node_id: 'node-2',
    revision: 2,
    run_id: 'run', base_revision: 1, reset: false,
    operations: [],
  });

  assert.equal(result.status, 'snapshot_needed');
}

function testInitialTargetMismatchDiscardsPatchAndNeedsSnapshot() {
  const state = stateFromTranscriptSnapshot({
    conversation_id: 'conv-1',
    node_id: 'node-1',
    revision: 0,
    run_revisions: { run: 0 },
    items: [{ id: 'message:old', type: 'user_message', content: 'old' }],
  });

  const result = applyTranscriptPatch(state, {
    type: 'transcript_patch',
    conversation_id: 'conv-1',
    node_id: 'node-2',
    revision: 1,
    run_id: 'run', base_revision: 0, reset: false,
    operations: [{ op: 'upsert', item: { id: 'message:new', type: 'user_message', content: 'new' }, index: 0 }],
  });

  assert.equal(result.status, 'snapshot_needed');
  assert.equal(result.state, state);
  assert.deepEqual(result.state.items.map((item) => item.id), ['message:old']);
}

function testTargetMismatchDiscardsPatchAndNeedsSnapshot() {
  const state = stateFromTranscriptSnapshot({
    conversation_id: 'conv-1',
    node_id: 'node-1',
    revision: 4,
    run_revisions: { run: 4 },
    items: [{ id: 'message:old', type: 'user_message', content: 'old' }],
  });

  const result = applyTranscriptPatch(state, {
    type: 'transcript_patch',
    conversation_id: 'conv-1',
    node_id: 'node-2',
    revision: 1,
    run_id: 'run', base_revision: 0, reset: false,
    operations: [{ op: 'upsert', item: { id: 'message:new', type: 'user_message', content: 'new' }, index: 0 }],
  });

  assert.equal(result.status, 'snapshot_needed');
  assert.equal(result.state, state);
  assert.deepEqual(result.state.items.map((item) => item.id), ['message:old']);
}

function testBlockTextAppendContract() {
  const source = fs.readFileSync(path.join(__dirname, '../src/types/transcript.ts'), 'utf8');
  assert.match(source, /op: 'upsert'/);
  assert.match(source, /op: 'remove'/);
  assert.match(source, /op: 'append_text'; id: string; block_id: string; text: string/);
  const state = stateFromTranscriptSnapshot({
    conversation_id: 'conv-1', node_id: 'node-1', revision: 1,
    run_revisions: { run: 1 },
    items: [{ id: 'process', type: 'assistant_process', node_id: 'node-1',
      blocks: [{ id: 'text', type: 'content', content: '开头', streaming: true }] }],
  });
  const patch = {
    type: 'transcript_patch', conversation_id: 'conv-1', node_id: 'node-1', revision: 2,
    run_id: 'run', base_revision: 1, reset: false,
    operations: [{ op: 'append_text', id: 'process', block_id: 'text', text: '😀\n结尾' }],
  };
  const result = applyTranscriptPatch(state, patch);
  assert.equal(result.status, 'applied');
  assert.equal(result.state.items[0].blocks[0].content, '开头😀\n结尾');
  assert.equal(state.items[0].blocks[0].content, '开头');
  assert.equal(applyTranscriptPatch(result.state, patch).status, 'ignored');
  assert.equal(applyTranscriptPatch(state, { ...patch,
    operations: [{ ...patch.operations[0], block_id: 'missing' }],
  }).status, 'snapshot_needed');
}

function testSnapshotAndDuplicateSubscriptionsShareRunCursor() {
  const item = { id: 'process', type: 'assistant_process', node_id: 'node',
    blocks: [{ id: 'text', type: 'content', content: '快照文字😀', streaming: true }] };
  const state = stateFromTranscriptSnapshot({
    conversation_id: 'conv', node_id: 'node', revision: 0,
    run_revisions: { run: 5 }, items: [item],
  });
  // 第四、第五个事件没有展示变化，快照仍须带上已经应用的运行游标。
  const patch = {
    type: 'transcript_patch', conversation_id: 'conv', node_id: 'node', run_id: 'run',
    revision: 6, base_revision: 3, reset: false,
    operations: [{ op: 'append_text', id: 'process', block_id: 'text', text: '末尾' }],
  };
  const result = applyTranscriptPatch(state, patch);
  assert.equal(result.status, 'applied');
  assert.equal(result.state.items[0].blocks[0].content, '快照文字😀末尾');
  assert.equal(applyTranscriptPatch(result.state, patch).status, 'ignored');
  const finalPatch = { ...patch, revision: 3, base_revision: null, reset: true, terminal: true,
    operations: [{ op: 'upsert', index: 0, item: {
      id: 'answer', type: 'assistant_answer', node_id: 'node', content: '快照文字😀末尾',
    } }],
  };
  const final = applyTranscriptPatch(result.state, finalPatch);
  assert.equal(final.status, 'applied', '瞬态事件已经回收时，最终规范快照仍必须落地');
  assert.equal(final.state.runRevisions.run, null);
  assert.deepEqual(final.state.items.map(item => item.id), ['answer']);
  assert.equal(applyTranscriptPatch(final.state, patch).status, 'ignored');
  assert.equal(applyTranscriptPatch(final.state, finalPatch).status, 'ignored');
  const terminal = stateFromTranscriptSnapshot({
    conversation_id: 'conv', node_id: 'node', revision: 0,
    run_revisions: { run: null }, items: [item],
  });
  assert.equal(applyTranscriptPatch(terminal, patch).status, 'ignored');
}

function testPlanStateRefreshPathIsGone() {
  const manager = fs.readFileSync(path.join(__dirname, '../src/services/streamManager.ts'), 'utf8');
  const mainPage = fs.readFileSync(path.join(__dirname, '../src/pages/MainPage.tsx'), 'utf8');
  const messageApi = fs.readFileSync(path.join(__dirname, '../src/api/message.ts'), 'utf8');
  const taskNotificationsApi = fs.readFileSync(path.join(__dirname, '../src/api/taskNotifications.ts'), 'utf8');
  const renderer = fs.readFileSync(path.join(__dirname, '../src/components/transcript/TranscriptItemRenderer.tsx'), 'utf8');
  assert.match(manager, /type !== 'transcript_patch'/);
  assert.match(manager, /onTranscriptPatch/);
  assert.match(manager, /startPlanActionStream/);
  assert.match(messageApi, /answerPlanQuestion/);
  assert.match(messageApi, /approvePlan/);
  assert.match(messageApi, /rejectPlan/);
  assert.match(taskNotificationsApi, /transcript_patch/);
  assert.match(taskNotificationsApi, /bind:/);
  assert.match(taskNotificationsApi, /delete:/);
  assert.match(renderer, /case 'run_status':\s*return <RunStatusTranscriptItem item=\{item\} onRetry=\{onRetry\} \/>;/);
  assert.doesNotMatch(renderer, /case 'run_status':\s*return <UnknownTranscriptItem/);
  assert.match(mainPage, /messageApi\.answerPlanQuestion/);
  assert.match(mainPage, /messageApi\.approvePlan/);
  assert.match(mainPage, /messageApi\.rejectPlan/);
  assert.match(mainPage, /onTranscriptPatch\(\(patch, sourceRun\)/);
  assert.match(mainPage, /shouldPatchRunIntoMainConversation\(sourceRun\)/);
  assert.match(mainPage, /operation\.item\.parent_node_id === visible\.tipNodeId/);
  assert.match(mainPage, /if \(!targetLandedFromVisibleNode\) return/);
  assert.match(mainPage, /getBranchNodeIds\(treeData\?\.nodes \?\? \[\], selectedBranchTipId\)/);
  assert.match(mainPage, /setCurrentNodeIdLocal\(patch\.node_id\)/);
  assert.match(mainPage, /loadTranscriptSnapshot\(patch\.conversation_id, patch\.node_id\)/);
  assert.match(
    mainPage,
    /await loadTranscriptSnapshot\(patch\.conversation_id, patch\.node_id\)[\s\S]{0,320}applyTranscriptPatch\(transcriptStateRef\.current, patch\)/,
  );
  assert.match(mainPage, /reason: 'plan-action-failed-calibration'[\s\S]{0,80}include: \['transcript'\]/);
  assert.doesNotMatch(mainPage, /patchTargetsVisibleRun/);
  assert.doesNotMatch(mainPage, new RegExp(['计划动作', ' stream 接口暂未接线'].join('')));
  assert.doesNotMatch(mainPage, /handlePlanActionNotConnected/);
  assert.doesNotMatch(mainPage, /services\/plans/);
  assert.doesNotMatch(manager, new RegExp(`${['onPlan', 'State'].join('')}|${['plan', 'state'].join('_')}`));
  assert.doesNotMatch(messageApi, new RegExp(`${['plan', 'state'].join('_')}`));
  assert.doesNotMatch(mainPage, new RegExp(`reason: '${['plan', 'state'].join('-')}'|${['stream', 'finished', 'transcript'].join('-')}`));
  assert.doesNotMatch(
    mainPage,
    new RegExp(`reason: '${['stream', 'finished'].join('-')}-[^']+'[\\s\\S]{0,180}include: \\[[^\\]]*'transcript'`),
  );
  assert.match(
    mainPage,
    /transcriptState\.conversationId === conversationId[\s\S]{0,120}transcriptState\.nodeId === selectedBranchTipId[\s\S]{0,80}return;/,
  );
}

function testEqualIndexUpsertsKeepOperationOrder() {
  const state = stateFromTranscriptSnapshot({
    conversation_id: 'conv-1',
    node_id: 'node-1',
    revision: 1,
    run_revisions: { run: 1 },
    items: [{ id: 'message:root', type: 'user_message', node_id: 'node-1', content: 'root' }],
  });

  const result = applyTranscriptPatch(state, {
    type: 'transcript_patch',
    conversation_id: 'conv-1',
    node_id: 'node-1',
    revision: 2,
    run_id: 'run', base_revision: 1, reset: false,
    operations: [
      { op: 'upsert', item: { id: 'message:continue', type: 'user_message', node_id: 'node-1', content: 'continue' }, index: 1 },
      { op: 'upsert', item: { id: 'process:node-1:0', type: 'assistant_process', node_id: 'node-1', blocks: [] }, index: 1 },
    ],
  });

  assert.equal(result.status, 'applied');
  assert.deepEqual(
    result.state.items.map((item) => item.id),
    ['message:root', 'message:continue', 'process:node-1:0'],
  );
}

function testReparentedNodeNeedsAncestorSnapshot() {
  const state = stateFromTranscriptSnapshot({
    conversation_id: 'conv-1',
    node_id: 'node-new',
    revision: 1,
    run_revisions: { run: 1 },
    items: [{ id: 'user', type: 'user_message', node_id: 'node-new', parent_node_id: 'node-old', content: '继续' }],
  });
  const result = applyTranscriptPatch(state, {
    type: 'transcript_patch',
    conversation_id: 'conv-1',
    node_id: 'node-new',
    revision: 2,
    run_id: 'run', base_revision: 1, reset: false,
    operations: [{
      op: 'upsert', index: 2,
      item: { ...state.items[0], parent_node_id: 'node-compact' },
    }],
  });
  assert.equal(result.status, 'snapshot_needed', '重挂节点的增量不包含新增的压缩祖先，必须校准完整分支');
  assert.equal(result.state, state);
}

function testAncestorPatchKeepsIndependentRevisionAndDescendantItems() {
  const state = stateFromTranscriptSnapshot({
    conversation_id: 'conv-1', node_id: 'leaf', revision: 50,
    run_revisions: { leaf: 50 },
    items: [{ id: 'answer', type: 'assistant_answer', node_id: 'leaf', content: '保留输出' }],
  });
  const patch = {
    type: 'transcript_patch', conversation_id: 'conv-1', node_id: 'root', revision: 3,
    run_id: 'root', base_revision: null, reset: true,
    operations: [{ op: 'upsert', index: 0, item: { id: 'summary', type: 'prune_summary', node_id: 'root' } }],
  };
  const branch = new Set(['leaf', 'root']);
  const first = applyTranscriptPatch(state, patch, branch);
  assert.equal(first.status, 'applied');
  assert.equal(first.state.revision, 50);
  assert.equal(first.state.runRevisions.root, 3);
  assert.deepEqual(first.state.items.map((item) => item.id), ['summary', 'answer']);
  assert.equal(applyTranscriptPatch(first.state, patch, branch).status, 'ignored');
  assert.equal(applyTranscriptPatch(first.state, { ...patch, revision: 5, base_revision: 4, reset: false }, branch).status, 'snapshot_needed');
  assert.equal(applyTranscriptPatch(first.state, { ...patch, node_id: 'sibling' }, branch).status, 'snapshot_needed');
}

function testAncestorSummaryAndLeafStreamCanUpdateIndependently() {
  const ancestor = { id: 'parent-answer', type: 'assistant_answer', node_id: 'parent', content: '原回答' };
  const question = { id: 'question', type: 'user_message', node_id: 'leaf', content: '当前问题' };
  const answer = { id: 'answer', type: 'assistant_process', node_id: 'leaf', blocks: [] };
  const branch = new Set(['leaf', 'empty', 'parent']);
  let state = stateFromTranscriptSnapshot({
    conversation_id: 'conv-1', node_id: 'leaf', revision: 10, items: [ancestor, question, answer],
    run_revisions: { leaf: 10 },
  });
  const summary = { id: 'summary', type: 'prune_summary', node_id: 'empty', content: '祖先摘要' };
  state = applyTranscriptPatch(state, {
    conversation_id: 'conv-1', node_id: 'empty', revision: 1,
    run_id: 'empty', base_revision: null, reset: true,
    operations: [{ op: 'upsert', item: summary, index: 0 }],
  }, branch).state;
  assert.deepEqual(state.items.map(item => item.id), ['parent-answer', 'summary', 'question', 'answer']);
  state = applyTranscriptPatch(state, {
    conversation_id: 'conv-1', node_id: 'leaf', revision: 11,
    run_id: 'leaf', base_revision: 10, reset: false,
    operations: [{ op: 'upsert', item: { ...answer, blocks: [{ type: 'content', content: '继续输出' }] }, index: 1 }],
  }, branch).state;
  assert.deepEqual(state.items.map(item => item.id), ['parent-answer', 'summary', 'question', 'answer']);
  assert.equal(state.items[0], ancestor);
  assert.equal(state.items[1], summary);
  assert.equal(state.items[2], question);
  assert.equal(state.items[3].blocks[0].content, '继续输出');
}

testAncestorSummaryAndLeafStreamCanUpdateIndependently();
testAncestorPatchKeepsIndependentRevisionAndDescendantItems();
testTargetMismatchNeedsSnapshot();
testInitialTargetMismatchDiscardsPatchAndNeedsSnapshot();
testTargetMismatchDiscardsPatchAndNeedsSnapshot();
testEqualIndexUpsertsKeepOperationOrder();
testReparentedNodeNeedsAncestorSnapshot();
testBlockTextAppendContract();
testSnapshotAndDuplicateSubscriptionsShareRunCursor();
testPlanStateRefreshPathIsGone();
console.log('transcriptPatch tests passed');
