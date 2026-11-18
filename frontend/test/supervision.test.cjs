const assert = require('node:assert/strict');
const { test } = require('node:test');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const ts = require('typescript');

test('双输入入口沿用监督者模型并串行排队，不把命令当作监督阻塞运行', async () => {
  const calls = [];
  const module = { exports: {} };
  const source = fs.readFileSync(path.join(__dirname, '../src/services/supervision.ts'), 'utf8');
  const compiled = ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.CommonJS } }).outputText;
  const dependencies = {
    '../api/execution': { executionApi: { enqueue: async (...args) => { calls.push(args); return { queued_messages: [] }; } } },
    '../api/message': { messageApi: { getActiveStreams: async () => [
      { run_id: 'supervisor-run', kind: 'chat', done: false },
      { run_id: 'command-run', kind: 'command', done: false },
      { run_id: 'finished-run', kind: 'chat', done: true },
    ] } },
    '../utils/identifiers': { createQueuedMessageId: () => 'queued-message' },
  };
  vm.runInNewContext(`(function(require, module, exports) { ${compiled}\n})`)(key => dependencies[key], module, module.exports);
  const files = [{ filename: '要求.txt', blob: { blob_id: 'attachment' } }];
  await module.exports.sendToSupervisor({
    id: 'supervisor', current_node_id: 'latest-tip', model_id: 'supervisor-model', provider_id: 'supervisor-provider',
    reasoning_effort: 'high', thinking_enabled: true,
  }, { content: '补充要求', import_files: files, model_id: 'executor-model', provider_id: 'executor-provider' });
  const [conversationId, id, request, blockers] = calls[0];
  assert.equal(conversationId, 'supervisor');
  assert.equal(id, 'queued-message');
  assert.equal(request.model_id, 'supervisor-model');
  assert.equal(request.provider_id, 'supervisor-provider');
  assert.equal(request.reasoning_effort, 'high');
  assert.equal(request.tool_permission_mode, 'full_allow');
  assert.equal(request.task_context_mode, 'detached');
  assert.equal(request.parent_node_id, 'latest-tip');
  assert.equal(request.import_files, files);
  assert.equal(Array.from(blockers).join(','), 'supervisor-run');
});


test('监督派发消息只读，用户排队消息仍可编辑和删除', () => {
  const React = require('react');
  const { renderToStaticMarkup } = require('react-dom/server');
  const source = fs.readFileSync(path.join(__dirname, '../src/components/ChatInput.tsx'), 'utf8');
  const tree = ts.createSourceFile('ChatInput.tsx', source, ts.ScriptTarget.Latest, true, ts.ScriptKind.TSX);
  let queue;
  function visit(node) {
    if (ts.isJsxExpression(node) && node.expression?.getText(tree).startsWith('queuedMessages.length > 0 &&')) queue = node.expression.getText(tree);
    ts.forEachChild(node, visit);
  }
  visit(tree);
  assert.ok(queue);
  const compiled = ts.transpileModule(`module.exports = (${queue});`, {
    compilerOptions: { module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX },
  }).outputText;
  const wrapper = ({ children }) => children;
  for (const editable of [false, true]) {
    const module = { exports: {} };
    vm.runInNewContext(compiled, {
      require, module, exports: module.exports, queuedMessages: [{ id: 'message', content: '本轮执行要求', error: null, canSteer: false }],
      queueExpanded: true, editingQueuedMessageId: null, steeringQueuedMessageId: null,
      Button: wrapper, TextTooltip: wrapper, ChevronDown: wrapper, Pencil: wrapper, Check: wrapper, Trash2: wrapper,
      cn: () => '', onSteerQueuedMessage: undefined,
      onUpdateQueuedMessage: editable ? () => {} : undefined,
      onDeleteQueuedMessage: editable ? () => {} : undefined,
    });
    const html = renderToStaticMarkup(module.exports);
    assert.ok(html.includes('本轮执行要求'));
    assert.equal(html.includes('aria-label="编辑排队消息 1"'), editable);
    assert.equal(html.includes('aria-label="删除排队消息 1"'), editable);
  }
});


test('模型选择在首次发送前属于监督者，发送后主对话与侧栏各自标明角色', () => {
  const { renderToStaticMarkup } = require('react-dom/server');
  const source = fs.readFileSync(path.join(__dirname, '../src/components/ChatInput.tsx'), 'utf8');
  const tree = ts.createSourceFile('ChatInput.tsx', source, ts.ScriptTarget.Latest, true, ts.ScriptKind.TSX);
  const declarations = [];
  let modelButton, dialogTitle;
  function visit(node) {
    if (ts.isVariableDeclaration(node) && ['supervised', 'modelRole', 'modelSelectionLabel'].includes(node.name.getText(tree))) {
      declarations.push(`const ${node.getText(tree)};`);
    }
    if (ts.isJsxElement(node)) {
      if (node.openingElement.tagName.getText(tree) === 'button' && node.openingElement.getText(tree).includes('onClick={handleOpenModelDialog}')) modelButton = node.getText(tree);
      if (node.openingElement.tagName.getText(tree) === 'DialogTitle' && node.getText(tree).includes('modelSelectionLabel')) dialogTitle = node.getText(tree);
    }
    ts.forEachChild(node, visit);
  }
  visit(tree);
  assert.ok(modelButton && dialogTitle);
  const compiled = ts.transpileModule(`${declarations.join('\n')} module.exports = <>${modelButton}${dialogTitle}</>;`, {
    compilerOptions: { module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX },
  }).outputText;
  const cases = [
    { variant: 'composer', conversationId: null, currentConversation: null, toolPermissionDraft: { mode: 'supervised' }, label: '监督者' },
    { variant: 'dock', conversationId: 'executor', currentConversation: { supervised: true }, label: '执行者' },
    { variant: 'compact', conversationId: 'supervisor', conversation: { supervised: true }, label: '监督者' },
    { variant: 'composer', conversationId: null, currentConversation: null, toolPermissionDraft: { mode: 'default' }, label: null },
  ];
  for (const state of cases) {
    const module = { exports: {} };
    vm.runInNewContext(compiled, {
      require, module, exports: module.exports, conversation: undefined, currentConversation: null, toolPermissionDraft: undefined,
      disabled: false, isStreaming: false, isCurrentProxy: false, currentModel: '选定模型', currentReasoningEffort: null,
      handleOpenModelDialog: () => {}, DialogTitle: ({ children }) => children, ChevronDown: () => null, ...state,
    });
    const html = renderToStaticMarkup(module.exports);
    assert.ok(html.includes(`aria-label="选择${state.label ?? ''}模型"`));
    assert.equal(html.includes('>监督者</span>'), state.label === '监督者');
    assert.equal(html.includes('>执行者</span>'), state.label === '执行者');
    assert.ok(html.includes('选定模型'));
  }
});
