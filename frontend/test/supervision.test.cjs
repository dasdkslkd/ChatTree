const assert = require('node:assert/strict');
const { test } = require('node:test');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const ts = require('typescript');

test('完成报告待监督验收，只有监督者确认后显示最终完成，普通对话不变', () => {
  const React = require('react');
  const { renderToStaticMarkup } = require('react-dom/server');
  const module = { exports: {} };
  const source = fs.readFileSync(path.join(__dirname, '../src/components/GoalBar.tsx'), 'utf8');
  const compiled = ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX } }).outputText;
  const wrapper = ({ children }) => children;
  const dependencies = {
    './ui/button': { Button: wrapper }, './ui/input': { Input: wrapper }, './ui/textarea': { Textarea: wrapper },
    './ui/text-tooltip': { TextTooltip: wrapper },
    './ui/dialog': { Dialog: ({ open, children }) => open ? children : null },
  };
  vm.runInNewContext(`(function(require, module, exports) { ${compiled}\n})`)(key => dependencies[key] || require(key), module, module.exports);
  for (const [supervised, accepted, label] of [
    [true, false, '待监督验收'], [true, true, '监督验收完成'], [false, false, '目标已完成'],
  ]) {
    const html = renderToStaticMarkup(React.createElement(module.exports.GoalBar, {
      goal: { status: 'complete', objective: '验收目标', supervision_accepted: accepted, tokens_used: 0, token_budget: null },
      supervised, open: false,
    }));
    assert.ok(html.includes(label), html);
    if (supervised && !accepted) assert.ok(!html.includes('目标已完成') && !html.includes('监督验收完成'));
  }
});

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
