const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const ts = require('typescript');
const { test } = require('node:test');

const source = ts.createSourceFile('MainPage.tsx', fs.readFileSync(path.join(__dirname, '../src/pages/MainPage.tsx'), 'utf8'), ts.ScriptTarget.Latest, true, ts.ScriptKind.TSX);
let declaration;
function visit(node) {
  if (ts.isVariableDeclaration(node) && node.name.getText(source) === 'handleToolPermissionModeChange') declaration = node;
  ts.forEachChild(node, visit);
}
visit(source);
assert.ok(declaration);
const code = ts.transpileModule(`const ${declaration.getText(source)}; return handleToolPermissionModeChange;`, {
  compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.CommonJS },
}).outputText;

function setup(runId, update) {
  const drafts = [], tracked = [], errors = [], requests = [];
  const conversation = { current: 'conversation' };
  const bindings = {
    useCallback: (fn) => fn,
    currentSteerRunId: runId,
    runsApi: { updatePermissionMode: async (...args) => { requests.push(args); return update(...args); } },
    streamManager: { trackRun: (run) => tracked.push(run) },
    currentConversationIdRef: conversation,
    updateToolPermissionDraft: (draft) => drafts.push(draft),
    createToolPermissionDraft: (mode) => ({ mode, explicit: false }),
    toast: { error: (text) => errors.push(text) },
    getApiErrorMessage: (_error, message) => message,
  };
  return { change: new Function(...Object.keys(bindings), code)(...Object.values(bindings)), drafts, tracked, errors, requests, conversation };
}

test('运行中切换提交当前运行，确认前不伪装生效', async () => {
  let resolve;
  const h = setup('current-run', () => new Promise((r) => { resolve = r; }));
  const change = h.change('full_allow');
  assert.deepEqual(h.requests, [['current-run', 'full_allow']]);
  assert.deepEqual(h.drafts, []);
  const run = { run_id: 'current-run', conversation_id: 'conversation', metadata: { permission_mode: 'full_allow' } };
  resolve(run);
  await change;
  assert.deepEqual(h.tracked, [run]);
  assert.deepEqual(h.drafts, [{ mode: 'full_allow', explicit: false }]);
});

test('无运行时保留下一条消息权限，失败时保留原显示', async () => {
  const idle = setup(undefined, () => assert.fail('空闲不应请求运行接口'));
  await idle.change('ask_always');
  assert.deepEqual(idle.drafts, [{ mode: 'ask_always', explicit: true }]);
  const failed = setup('current-run', async () => { throw new Error('失败'); });
  await failed.change('full_allow');
  assert.deepEqual(failed.drafts, []);
  assert.equal(failed.errors.length, 1);
});

test('切换对话后返回的权限确认不覆盖另一对话', async () => {
  const h = setup('current-run', async () => ({ run_id: 'current-run', conversation_id: 'conversation' }));
  const change = h.change('auto_approve');
  h.conversation.current = 'another';
  await change;
  assert.deepEqual(h.drafts, []);
  assert.equal(h.tracked.length, 1);
});
