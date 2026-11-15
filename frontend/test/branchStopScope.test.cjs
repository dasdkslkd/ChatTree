const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const ts = require('typescript');
const { test } = require('node:test');
const { renderToStaticMarkup } = require('react-dom/server');
const { Square, ArrowUp, Loader2 } = require('lucide-react');

function TextTooltip({ children }) {
  return children;
}

const mainPage = fs.readFileSync(path.join(__dirname, '../src/pages/MainPage.tsx'), 'utf8');
const stopHandlerMatch = mainPage.match(/const handleStopStreaming = useCallback\(\(\) => \{[\s\S]*?\n  \}, \[/);

assert.ok(stopHandlerMatch, 'MainPage should define handleStopStreaming');

const stopHandler = stopHandlerMatch[0];

assert.equal(
  stopHandler.includes('runsApi.stopConversation'),
  false,
  'current branch stop must not call conversation-wide stop',
);
assert.ok(
  stopHandler.includes('currentBranchStoppableRunIds.map((runId) => streamManager.stopRun(runId))'),
  'current branch stop should stop only branch-scoped stoppable runs',
);

require.extensions['.ts'] = function loadTs(module, filename) {
  module._compile(ts.transpileModule(fs.readFileSync(filename, 'utf8'), {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
    fileName: filename,
  }).outputText, filename);
};
const { getBranchNodeIds, getStoppableRunIdsForSelectedBranch, isRunBlockingSelectedBranch } = require('../src/utils/runVisibility.ts');
const pageSource = ts.createSourceFile('MainPage.tsx', mainPage, ts.ScriptTarget.Latest, true, ts.ScriptKind.TSX);
const inputSource = ts.createSourceFile('ChatInput.tsx', fs.readFileSync(
  path.join(__dirname, '../src/components/ChatInput.tsx'), 'utf8',
), ts.ScriptTarget.Latest, true, ts.ScriptKind.TSX);

function findNodes(source, predicate) {
  const matches = [];
  function visit(node) {
    if (predicate(node)) matches.push(node);
    ts.forEachChild(node, visit);
  }
  visit(source);
  return matches;
}

function execute(code, bindings) {
  const output = ts.transpileModule(code, {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022, jsx: ts.JsxEmit.ReactJSX },
    fileName: 'StopControls.tsx',
  }).outputText;
  return new Function('require', 'exports', ...Object.keys(bindings), output)(require, {}, ...Object.values(bindings));
}

const declarations = findNodes(pageSource, ts.isVariableDeclaration);
const pageSelection = ['currentBranchStreamingRunIds', 'currentBranchStoppableRunIds', 'currentBranchHasStreamingChat', 'currentSteerRunId', 'handleStopStreaming']
  .map((name) => `const ${declarations.find((node) => node.name.getText(pageSource) === name).getText(pageSource)};`).join('\n');
const inputCalls = findNodes(pageSource, (node) => ts.isJsxSelfClosingElement(node) && node.tagName.getText(pageSource) === 'ChatInput');
assert.equal(inputCalls.length, 2, '覆盖新对话和已有对话两处消息框');
const inputProps = inputCalls.map((node) => node.attributes.properties
  .filter((prop) => ['onStop', 'isStreaming', 'disabled', 'canSteer'].includes(prop.name.getText(pageSource)))
  .map((prop) => `${prop.name.getText(pageSource)}: ${prop.initializer.expression.getText(pageSource)}`).join(','));
const keyboardEffect = findNodes(pageSource, (node) => ts.isCallExpression(node)
  && node.expression.getText(pageSource) === 'useEffect'
  && node.arguments[0].getText(pageSource).includes('handleGlobalKeyDown'))[0];
const inputDeclarations = findNodes(inputSource, ts.isVariableDeclaration);
const inputStart = inputDeclarations.find((node) => node.name.getText(inputSource) === 'inputDisabled').parent.parent.getStart(inputSource);
const inputEnd = inputDeclarations.find((node) => node.name.getText(inputSource) === 'referNodeCandidates').parent.parent.getStart(inputSource);
const sendLabelDeclaration = inputDeclarations.find((node) => node.name.getText(inputSource) === 'sendLabel');
const buttonExpression = findNodes(inputSource, (node) => ts.isConditionalExpression(node)
  && node.getText(inputSource).includes('aria-label="终止生成"'));
assert.equal(buttonExpression.length, 1, '发送和停止应共用唯一控制区');
const textarea = findNodes(inputSource, (node) => ts.isJsxSelfClosingElement(node)
  && node.tagName.getText(inputSource) === 'textarea' && node.getText(inputSource).includes('ref={textareaRef}'))[0];

const nodes = [
  { id: 'root', parent_id: null }, { id: 'source', parent_id: 'root' },
  { id: 'leaf', parent_id: 'source' }, { id: 'sibling', parent_id: 'root' },
];
const summaryRun = {
  runId: 'summary', kind: 'direct_response', status: 'streaming', anchorNodeId: 'source', targetNodeId: 'source',
  metadata: { slash_command: { name: 'prune-summary' } },
};
const chatRun = { runId: 'chat', kind: 'chat', status: 'streaming', anchorNodeId: 'source', targetNodeId: 'leaf' };

// 执行真实页面的范围计算、调用属性和停止回调，再渲染真实消息框控制区；只替换网络及宿主边界。
function harness(runs, tip = 'leaf') {
  const stopped = [];
  const sent = [];
  const syncs = [];
  let keydown;
  let modalOpen = false;
  let queue = [
    { id: 'current', conversationId: 'conv', nodeId: tip },
    { id: 'sibling', conversationId: 'conv', nodeId: 'sibling' },
    { id: 'other', conversationId: 'other', nodeId: tip },
  ];
  const bindings = {
    activeRunStates: runs, selectedBranchTipId: tip, currentBranchNodeIds: getBranchNodeIds(nodes, tip),
    goal: null, currentConversation: { id: 'conv' }, getStoppableRunIdsForSelectedBranch, isRunBlockingSelectedBranch,
    useMemo: (callback) => callback(), useCallback: (callback) => callback, useEffect: (callback) => callback(),
    streamManager: { async stopRun(id) { stopped.push(id); }, getConversationStates: () => [] },
    updateQueuedMessages(update) { queue = update(queue); }, setBackendActiveStreamConversationCounts(update) { update(new Map()); },
    async scheduleConversationSync(id, request) { syncs.push({ id, ...request }); },
    window: { addEventListener(_event, callback) { keydown = callback; }, removeEventListener() {} },
    document: { querySelector: () => modalOpen },
    switchSiblingBranch() {}, toggleChatViewMode() {}, saveComposerDraft() {}, sidebarCollapsed: false,
  };
  const controls = execute(`${pageSelection}\n${keyboardEffect.getText(pageSource)};\nreturn [${inputProps.map((props) => `{${props}}`).join(',')}];`, bindings);
  return {
    stopped, sent, syncs, controls,
    get queue() { return queue; },
    key(event = {}, modal = false) {
      modalOpen = modal;
      keydown({ key: 'Escape', target: { tagName: 'DIV' }, ...event });
    },
    render(value = '', index = 1, defaultFollowUpMode = 'queue') {
      const modeDeclaration = inputDeclarations.find((node) => node.name.getText(inputSource) === 'followUpMode');
      const element = execute(`const ${modeDeclaration.getText(inputSource)};\nconst ${sendLabelDeclaration.getText(inputSource)};\n${inputSource.text.slice(inputStart, inputEnd)}\nreturn <>${textarea.getText(inputSource)}{${buttonExpression[0].getText(inputSource)}}</>;`, {
        ...controls[index], value, isSending: false, variant: 'dock', supervised: false, textareaRef: { current: null },
        defaultFollowUpMode, followUpOverride: null, slashRegistry: { match: (text) => text.startsWith('/') ? {} : null },
        cn: (...classes) => classes.filter(Boolean).join(' '), Square, ArrowUp, Loader2, TextTooltip,
        handleSend: () => sent.push(value),
      });
      const control = element.props.children[1];
      const button = control?.type === TextTooltip ? control.props.children : control;
      return { html: renderToStaticMarkup(element), button };
    },
  };
}

test('摘要单独运行时，两处消息框显示停止按钮且不阻塞发送', async () => {
  for (const tip of ['source', 'leaf']) {
    const app = harness([summaryRun], tip);
    for (const index of [0, 1]) {
      const empty = app.render('', index);
      assert.match(empty.html, /aria-label="终止生成"/);
      assert.equal(app.controls[index].isStreaming, false);
      assert.equal(app.controls[index].disabled, false);
      assert.doesNotMatch(empty.html, /<textarea[^>]*disabled/);
      assert.equal(app.render('  ', index).button.props['aria-label'], '终止生成');
      const draft = app.render('继续普通对话', index);
      assert.equal(draft.button.props['aria-label'], '发送消息');
      assert.equal(draft.button.props.disabled, false);
      draft.button.props.onClick();
    }
    app.render().button.props.onClick();
    await new Promise(setImmediate);
    assert.deepEqual(app.stopped, ['summary']);
    assert.equal(app.queue.length, 3, '排队状态等待后端权威快照更新');
    assert.equal(app.sent.length, 2);
    assert.equal(app.syncs[0].reason, 'stop-streaming');
  }
});

test('普通流式、审批等待和摘要并行时，继续复用停止及发送队列行为', async () => {
  for (const status of ['streaming', 'waiting_approval']) {
    const app = harness([
      { ...chatRun, status }, summaryRun,
      { ...chatRun, runId: 'unrelated', targetNodeId: 'sibling' },
      { runId: 'owned', kind: 'command', status: 'streaming', cancellationParentRunId: 'chat' },
    ]);
    assert.equal(app.controls[1].isStreaming, true);
    assert.equal(app.controls[1].disabled, true);
    assert.doesNotMatch(app.render().html, /<textarea[^>]*disabled/);
    const draft = app.render('排队消息');
    assert.equal(draft.button.props['aria-label'], '加入发送队列');
    assert.equal(draft.button.props.disabled, false);
    app.render().button.props.onClick();
    await new Promise(setImmediate);
    assert.deepEqual(app.stopped, ['chat', 'summary', 'owned']);
  }
});

test('默认引导只作用于主运行，斜杠命令仍显示排队', () => {
  for (const index of [0, 1]) {
    const app = harness([chatRun]);
    assert.equal(app.render('补充要求', index, 'steer').button.props['aria-label'], '引导当前任务');
    assert.equal(app.render('/compact', index, 'steer').button.props['aria-label'], '加入发送队列');
    assert.equal(harness([summaryRun]).render('补充要求', index, 'steer').button.props['aria-label'], '发送消息');
  }
});

test('队头引导由后端确认出队，连续点击只提交一次，失败保留状态', async () => {
  const handler = `const ${declarations.find((node) => node.name.getText(pageSource) === 'handleSteerQueuedMessage').getText(pageSource)};`;
  for (const rejected of [false, true]) {
    let complete, fail;
    const pending = new Promise((resolve, reject) => { complete = resolve; fail = reject; });
    const requests = [], snapshots = [], errors = [];
    const steer = execute(`${handler}\nreturn handleSteerQueuedMessage;`, {
      useCallback: (callback) => callback,
      currentConversationIdRef: { current: 'conv' },
      visibleQueuedMessages: [{ id: 'head', canSteer: true }], currentSteerRunId: 'chat',
      steeringMessageIdsRef: { current: new Set() }, setSteeringQueuedMessageId() {},
      applyExecutionSnapshot: (...args) => snapshots.push(args),
      executionApi: { steerQueued: async (...args) => { requests.push(args); return await pending; } },
      toast: { error: (message) => errors.push(message) }, getApiErrorMessage: (_error, message) => message,
    });
    const sending = steer();
    await steer();
    assert.deepEqual(requests, [['conv', 'head', 'chat']]);
    assert.deepEqual(snapshots, []);
    if (rejected) fail(new Error('目标运行已结束'));
    else complete({ goal: null, queued_messages: [] });
    await sending;
    assert.equal(snapshots.length, rejected ? 0 : 1);
    assert.equal(errors.length, Number(rejected));
  }
});

test('切换到不相关分支或摘要进入终态后，不提供停止入口', async () => {
  const cases = [
    [[summaryRun], 'sibling'], [[summaryRun], 'root'],
    ...['completed', 'error', 'stopped'].map((status) => [[{ ...summaryRun, status }], 'leaf']),
    [[], 'leaf'],
  ];
  for (const [runs, tip] of cases) {
    const app = harness(runs, tip);
    assert.equal(app.controls[1].onStop, undefined);
    assert.equal(app.render().button.props['aria-label'], '发送消息');
    assert.equal(app.render().button.props.disabled, true);
    app.key();
    await new Promise(setImmediate);
    assert.deepEqual(app.stopped, []);
  }
});

test('摘要停止中仍有停止入口，但不能因此把普通发送变成排队', () => {
  const app = harness([{ ...summaryRun, status: 'stopping' }]);
  assert.equal(app.render().button.props['aria-label'], '终止生成');
  assert.equal(app.render('新消息').button.props['aria-label'], '发送消息');
});

test('Esc 可停止摘要，保留输入、组合输入和弹层的快捷键边界', async () => {
  for (const event of [
    { defaultPrevented: true }, { isComposing: true },
    { target: { tagName: 'TEXTAREA' } }, { target: { tagName: 'INPUT' } },
    { target: { tagName: 'DIV', isContentEditable: true } },
  ]) {
    const app = harness([summaryRun]);
    app.key(event);
    await new Promise(setImmediate);
    assert.deepEqual(app.stopped, []);
  }
  const app = harness([summaryRun]);
  app.key({}, true);
  await new Promise(setImmediate);
  assert.deepEqual(app.stopped, []);
  app.key();
  await new Promise(setImmediate);
  assert.deepEqual(app.stopped, ['summary']);
});
