const assert = require('node:assert/strict');
const fs = require('node:fs');
const ts = require('typescript');
require.extensions['.ts'] = (module, filename) => module._compile(ts.transpileModule(fs.readFileSync(filename, 'utf8'), {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 }, fileName: filename,
}).outputText, filename);
const { stateFromTranscriptSnapshot, mergeTranscriptPage, applyTranscriptPatch } = require('../src/utils/transcriptItems.ts');
const { createTranscriptRequestCoordinator } = require('../src/services/transcriptRequestCoordinator.ts');
const item = (node, content = node) => ({ id: `answer:${node}`, node_id: node, conversation_id: 'c', type: 'assistant_answer', content });
const page = (nodes, branch = ['a', 'b', 'c'], overrides = {}) => ({
  conversation_id: 'c', node_id: branch.at(-1), revision: 0, run_revisions: {},
  node_ids: nodes, branch_node_ids: branch, next_cursor: nodes[0] === branch[0] ? null : nodes[0],
  items: nodes.map(n => item(n)), ...overrides,
});
let state = stateFromTranscriptSnapshot({ conversation_id: null, node_id: null, revision: 0, run_revisions: {}, items: [] });
state = mergeTranscriptPage(state, page(['c']), false);
assert.equal(state.window.nextCursor, 'c');
state = mergeTranscriptPage(state, page(['a', 'b']), true);
assert.deepEqual(state.items.map(i => i.node_id), ['a', 'b', 'c']);
assert.equal(state.window.nextCursor, null);
state = mergeTranscriptPage(state, page(['c'], undefined, { items: [item('c', 'new')] }), false);
assert.deepEqual(state.items.map(i => i.content), ['a', 'b', 'new'], '终态刷新保留已加载的祖先');
state = mergeTranscriptPage(state, page(['b', 'c']), true);
assert.equal(state.items.at(-1).content, 'new', '重复旧页不能覆盖已存在节点');
state = mergeTranscriptPage(state, page(['d'], ['a', 'd']), false);
assert.deepEqual(state.items.map(i => i.node_id), ['a', 'd'], '分支切换移除旧分支节点');
state = mergeTranscriptPage(state, page(['f'], ['a', 'd', 'e', 'f']), false);
assert.deepEqual(state.window.nodeIds, ['f'], '跳至远端节点时不能让旧窗口跨过未加载的中间节点');
assert.equal(state.window.nextCursor, 'f');
state = mergeTranscriptPage(state, page(['d', 'e'], ['a', 'd', 'e', 'f']), true);
assert.deepEqual(state.window.nodeIds, ['d', 'e', 'f']);

const processItem = { type: 'assistant_process', id: 'process:c', conversation_id: 'c', node_id: 'c', run_id: 'r',
  blocks: [{ type: 'content', id: 'block', content: 'old', streaming: true }] };
state = mergeTranscriptPage(state, page(['c'], undefined, { items: [processItem], run_revisions: { r: 1 } }), false);
const patch = { type: 'transcript_patch', conversation_id: 'c', node_id: 'c', run_id: 'r', revision: 2,
  base_revision: 1, reset: false, terminal: false, operations: [{ op: 'append_text', id: processItem.id, block_id: 'block', text: '+live' }] };
state = applyTranscriptPatch(state, patch).state;
state = mergeTranscriptPage(state, page(['c'], undefined, { items: [processItem], run_revisions: { r: 1 } }), false);
assert.equal(state.items.at(-1).blocks[0].content, 'old+live', '请求期间的新流式内容保留');
assert.equal(state.runRevisions.r, 2);
state = mergeTranscriptPage(state, page(['a', 'b']), true);
assert.equal(state.items.at(-1).blocks[0].content, 'old+live');
state = mergeTranscriptPage(state, page(['c'], undefined, { items: [item('c', 'final')], run_revisions: { r: null } }), false);
assert.equal(state.items.at(-1).content, 'final');
assert.equal(state.runRevisions.r, null);
state = mergeTranscriptPage(state, page(['c'], undefined, { items: [processItem], run_revisions: { r: 1 } }), false);
assert.equal(state.items.at(-1).content, 'final', '终态正文没有运行编号时，晚到的运行中快照也不能回退它');
assert.equal(state.runRevisions.r, null);

const onlyTail = mergeTranscriptPage(stateFromTranscriptSnapshot({ conversation_id: null, items: [], run_revisions: {} }), page(['c']), false);
const result = applyTranscriptPatch(onlyTail, { ...patch, node_id: 'a', reset: true }, new Set(['c', 'b', 'a']));
assert.equal(result.status, 'ignored', '未加载祖先的更新不扩展当前窗口');

(async () => {
  const pending = new Map();
  const snapshots = [];
  const loading = [];
  const coordinator = createTranscriptRequestCoordinator({
    fetchSnapshot: (_c, _n, signal, before) => new Promise(resolve => pending.set(before ?? 'latest', { resolve, signal })),
    getVisibleTarget: () => ({ conversationId: 'c', tipNodeId: 'c' }),
    onSnapshot: (value, older) => snapshots.push({ value, older }),
    onLoadingChange: value => loading.push(value), onErrorChange: error => assert.equal(error, null),
  });
  const target = { conversationId: 'c', tipNodeId: 'c' };
  const older = coordinator.request({ ...target, beforeNodeId: 'c' });
  const latest = coordinator.request(target);
  assert.equal(coordinator.request({ ...target, beforeNodeId: 'c' }), older);
  await Promise.resolve();
  assert.equal(pending.get('c').signal.aborted, false);
  pending.get('latest').resolve(page(['c']));
  await latest;
  assert.equal(loading.at(-1), true, '补页与当前页刷新可以独立完成');
  pending.get('c').resolve(page(['a', 'b']));
  await older;
  assert.deepEqual(snapshots.map(s => s.older), [false, true]);
  assert.equal(loading.at(-1), false);
  console.log('transcriptPagination tests passed');
})().catch(error => { console.error(error); process.exitCode = 1; });
