const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const ts = require('typescript');
const React = require('react');
const { renderToStaticMarkup } = require('react-dom/server');

require.extensions['.ts'] = function loadTs(module, filename) {
  module._compile(ts.transpileModule(fs.readFileSync(filename, 'utf8'), {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
    fileName: filename,
  }).outputText, filename);
};
const { formatClockTime } = require('../src/utils/time.ts');

const source = fs.readFileSync(
  path.join(__dirname, '../src/components/transcript/items/AssistantProcessItem.tsx'),
  'utf8',
);
const timelineSource = fs.readFileSync(
  path.join(__dirname, '../src/components/transcript/items/AssistantProcessTimeline.tsx'),
  'utf8',
);
const rendererSource = fs.readFileSync(
  path.join(__dirname, '../src/components/transcript/TranscriptItemRenderer.tsx'),
  'utf8',
);
const answerSource = fs.readFileSync(
  path.join(__dirname, '../src/components/transcript/items/AssistantAnswerItem.tsx'),
  'utf8',
);

function testAssistantProcessUsesTypedBlocksOnly() {
  assert.match(source, /const blocks = Array\.isArray\(item\.blocks\) \? item\.blocks : \[\]/);
  assert.match(source, /block\.type === 'tool_call'/);
  assert.match(source, /streaming: isLast && Boolean\(block\.streaming\)/);
  assert.doesNotMatch(source, /getActiveReasoningKey/);
  assert.doesNotMatch(source, /item\.props\?\.timeline|timeline\.length === 0 && !hasPersistedTimeline/);
  assert.doesNotMatch(source, /appendAssistantContinuations/);
}

function testRunTerminalStatusHasSingleRenderer() {
  assert.doesNotMatch(timelineSource, /getStreamStatusLabel|statusLabel|text-destructive/);
  assert.doesNotMatch(answerSource, /getStreamStatusText|statusLabel|text-destructive/);
  assert.match(timelineSource, /timeline\.length === 0 && props\.status === 'running'/);
  assert.match(rendererSource, /item\.status === 'stopped' \? '已停止'/);
  assert.match(rendererSource, /className="transcript-run-status/);
}

function testAnswerTimeComesFromEachMessageInsteadOfSharedNode() {
  const node = { id: 'node-1', model_id: 'mock-model', timestamp: 1788673200 };
  const module = { exports: {} };
  const compiled = ts.transpileModule(answerSource, {
    compilerOptions: {
      module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022, jsx: ts.JsxEmit.ReactJSX,
    },
    fileName: 'AssistantAnswerItem.tsx',
  }).outputText;
  const imports = {
    '@/lib/utils': { cn: (...classes) => classes.filter(Boolean).join(' ') },
    '../../MarkdownContent': { default: ({ children }) => React.createElement('p', null, children) },
    '../../../store/conversationStore': { useConversationStore: (select) => select({ treeData: { nodes: [node] } }) },
    '../../../store/navigationStore': { useNavigationStore: (select) => select({}) },
    './itemText': require('../src/components/transcript/items/itemText.ts'),
    '../../../utils/time': { formatClockTime },
  };
  new Function('module', 'exports', 'require', compiled)(module, module.exports, (name) => imports[name] ?? require(name));
  const times = [1788673240, 1788686966.6633654, null];
  for (const [index, created_at] of times.entries()) {
    const html = renderToStaticMarkup(React.createElement(module.exports.AssistantAnswerItem, {
      item: {
        type: 'assistant_answer', id: `answer-${index}`, node_id: node.id,
        message_id: `message-${index}`, content: '剪枝摘要已生成', status: 'complete', created_at,
      },
    }));
    const expected = created_at === null ? 'mock-model' : `mock-model · ${formatClockTime(created_at)}`;
    assert.ok(html.includes(`class="msg-action-meta">${expected}</span>`), '同节点回答必须使用各自正式消息的时间，未提交消息不显示时间');
  }
}

function testPruneSummaryHasItsOwnExpandableMarkerOutsideProcessFold() {
  const item = {
    id: 'prune-summary:summary-1', type: 'prune_summary', node_id: 'source-node', run_id: 'prune-run',
    message_id: 'summary-1', content: '完整摘要正文', created_at: 1788686966.6633654,
    covered_node_ids: ['child-1', 'child-2'], covered_direct_child_ids: ['child-1'], coverage_notes: ['覆盖说明'],
  };
  const imports = {
    '@/lib/utils': { cn: (...classes) => classes.filter(Boolean).join(' ') },
    '../MarkdownContent': { default: ({ children }) => React.createElement('p', null, children) },
    '../../utils/time': require('../src/utils/time.ts'),
  };
  for (const name of ['AssistantAnswerItem', 'AssistantProcessItem', 'PlanApprovalCard', 'PlanQuestionCard', 'TaskNotificationCard', 'ToolApprovalCard', 'UserMessageItem']) {
    imports[`./items/${name}`] = { [name]: () => null };
  }
  function compile(source, extra = '') {
    const module = { exports: {} };
    const output = ts.transpileModule(source, {
      compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022, jsx: ts.JsxEmit.ReactJSX },
      fileName: 'Transcript.tsx',
    }).outputText;
    new Function('module', 'exports', 'require', output + extra)(module, module.exports, (name) => imports[name] ?? require(name));
    return module.exports;
  }
  const renderer = compile(rendererSource);
  const html = renderToStaticMarkup(React.createElement(renderer.TranscriptItemRenderer, { item }));
  assert.match(html, /class="transcript-prune-summary/);
  assert.match(html, /<details[^>]*><summary/);
  for (const text of ['从此处引入剪枝摘要', 'source-node', '覆盖 1 个子分支、2 个节点', '完整摘要正文', '覆盖说明', formatClockTime(item.created_at)]) {
    assert.ok(html.includes(text), text);
  }
  assert.doesNotMatch(html, /msg-action|复制消息|编辑消息|processed-fold|已处理/);
  imports['./TranscriptItemRenderer'] = renderer;
  const list = compile(fs.readFileSync(path.join(__dirname, '../src/components/transcript/TranscriptList.tsx'), 'utf8'), '\nexports.groupTranscriptItems = groupTranscriptItems;');
  const groups = list.groupTranscriptItems([
    { id: 'process-before', type: 'assistant_process', node_id: item.node_id, run_id: item.run_id },
    item,
    { id: 'process-after', type: 'assistant_process', node_id: item.node_id, run_id: item.run_id },
  ], []);
  assert.deepEqual(groups.map(group => group.kind), ['process', 'single', 'process']);
  assert.equal(groups[1].item, item, '摘要必须切断过程折叠分组');
  const progress = renderToStaticMarkup(React.createElement(renderer.TranscriptItemRenderer, {
    item: { type: 'run_status', status: 'running', message: '正在生成剪枝摘要' },
  }));
  assert.match(progress, /正在生成剪枝摘要/);
  assert.match(progress, /animate-spin/);
}

testAssistantProcessUsesTypedBlocksOnly();
testRunTerminalStatusHasSingleRenderer();
testAnswerTimeComesFromEachMessageInsteadOfSharedNode();
testPruneSummaryHasItsOwnExpandableMarkerOutsideProcessFold();

console.log('assistantProcessItem tests passed');
