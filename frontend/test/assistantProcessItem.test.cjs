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
  const node = { id: 'node-1', parent_id: 'root-node', user_content: '本轮输入', model_id: 'mock-model', timestamp: 1788673200 };
  const root = { id: 'root-node' };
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
    '../../../store/conversationStore': { useConversationStore: (select) => select({ treeData: { nodes: [root, node] } }) },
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
  const answerWithActions = renderToStaticMarkup(React.createElement(module.exports.AssistantAnswerItem, {
    item: { type: 'assistant_answer', node_id: node.id, content: '回答', created_at: null },
    onRetry: () => {}, onEditBranch: () => {},
  }));
  assert.match(answerWithActions, /aria-label="重试"/);
  assert.match(answerWithActions, /aria-label="编辑分叉"/);
}

function testPruneSummaryHasItsOwnExpandableMarkerOutsideProcessFold() {
  const item = {
    id: 'prune-summary:summary-1', type: 'prune_summary', node_id: 'source-node', run_id: 'prune-run',
    message_id: 'summary-1', content: '完整摘要正文', created_at: 1788686966.6633654,
    covered_node_ids: ['child-1', 'child-2'], covered_direct_child_ids: ['child-1'], coverage_notes: ['覆盖说明'],
  };
  const treeNodes = [];
  const imports = {
    '@/lib/utils': { cn: (...classes) => classes.filter(Boolean).join(' ') },
    '../MarkdownContent': { default: ({ children }) => React.createElement('p', null, children) },
    '../../utils/time': require('../src/utils/time.ts'),
    '../../store/conversationStore': { useConversationStore: (select) => select({ treeData: { nodes: treeNodes } }) },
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
  const html = renderToStaticMarkup(React.createElement(renderer.TranscriptItemRenderer, { item, expanded: true, onExpandedChange() {} }));
  const foldedSummary = renderToStaticMarkup(React.createElement(renderer.TranscriptItemRenderer, { item, expanded: false, onExpandedChange() {} }));
  assert.ok(!foldedSummary.includes('完整摘要正文'), '收起的摘要不挂载正文');
  assert.match(html, /class="transcript-prune-summary/);
  assert.match(html, /<details[^>]*><summary/);
  for (const text of ['从此处引入剪枝摘要', 'source-node', '覆盖 1 个子分支、2 个节点', '完整摘要正文', '覆盖说明', formatClockTime(item.created_at)]) {
    assert.ok(html.includes(text), text);
  }
  assert.doesNotMatch(html, /msg-action|复制消息|编辑消息|processed-fold|已处理/);
  imports['./TranscriptItemRenderer'] = renderer;
  imports['./items/AssistantProcessTimeline'] = { renderTimelineBlock: () => null };
  imports['./items/ToolCallRenderer'] = { ToolCallCard: () => null };
  imports['./items/AssistantProcessItem'] = { timelineFromBlocks: () => [] };
  const list = compile(fs.readFileSync(path.join(__dirname, '../src/components/transcript/TranscriptList.tsx'), 'utf8'), '\nexports.groupTranscriptItems = groupTranscriptItems; exports.ProcessedItemsFold = ProcessedItemsFold; exports.transcriptRows = transcriptRows;');
  const groups = list.groupTranscriptItems([
    { id: 'process-before', type: 'assistant_process', node_id: item.node_id, run_id: item.run_id },
    item,
    { id: 'process-after', type: 'assistant_process', node_id: item.node_id, run_id: item.run_id },
  ], []);
  assert.deepEqual(groups.map(group => group.kind), ['process', 'single', 'process']);
  assert.equal(groups[1].item, item, '摘要必须切断过程折叠分组');
  const compactItems = ['auto', 'manual'].map((trigger, index) => ({
    id: `compact:boundary-${index}`, type: 'compact', node_id: item.node_id,
    summary_message_id: `summary-${index}`, content: `第 ${index + 1} 次压缩摘要`,
    trigger, created_at: item.created_at + index,
  }));
  for (const compact of compactItems) {
    const markup = renderToStaticMarkup(React.createElement(renderer.TranscriptItemRenderer, { item: compact, expanded: true, onExpandedChange() {} }));
    assert.match(markup, /class="transcript-compact/);
    assert.match(markup, /<details[^>]*><summary/);
    assert.ok(markup.includes(compact.trigger === 'auto' ? '上下文已自动压缩' : '上下文已手动压缩'));
    assert.ok(markup.includes(compact.content));
    assert.doesNotMatch(markup, /processed-fold|已处理|来源节点/);
  }
  const compactGroups = list.groupTranscriptItems([
    { id: 'first-process', type: 'assistant_process', node_id: item.node_id, run_id: item.run_id, duration_ms: 12000 },
    compactItems[0],
    { id: 'second-process', type: 'assistant_process', node_id: item.node_id, run_id: item.run_id, duration_ms: 12000 },
    compactItems[1],
    { id: 'final-answer', type: 'assistant_answer', node_id: item.node_id },
  ], []);
  assert.deepEqual(compactGroups.map(group => group.kind), ['process', 'single']);
  assert.equal(compactGroups[0].duration, 12000, '同一运行的耗时不能因压缩分段而重复累加');
  assert.deepEqual(compactGroups[0].items.filter(entry => entry.type === 'compact').map(entry => entry.id),
    compactItems.map(compact => compact.id), '同一节点的多次压缩必须保持独立边界');
  const folded = renderToStaticMarkup(React.createElement(list.ProcessedItemsFold, {
    items: compactGroups[0].items, totalDuration: compactGroups[0].duration,
    expanded: false, onToggle: () => {},
  }));
  assert.equal((folded.match(/class="processed-fold-button"/g) ?? []).length, 1);
  assert.doesNotMatch(folded, /transcript-compact|processed-blocks-inner/,
    '收起时不能挂载过程与压缩正文');
  const foldedRows = list.transcriptRows(compactGroups, {});
  assert.deepEqual(foldedRows.map(row => row.kind), ['fold', 'item']);
  const expandedRows = list.transcriptRows(compactGroups, { 'fold:first-process:false': true });
  assert.deepEqual(expandedRows.filter(row => row.item?.type === 'compact').map(row => row.item.id),
    compactItems.map(item => item.id), '展开后压缩边界仍在同一组内按顺序出现');
  const running = list.groupTranscriptItems([{ id: 'live', type: 'assistant_process', node_id: 'n', run_id: 'r', status: 'running' }], []);
  assert.equal(list.transcriptRows(running, {})[0].expanded, true);
  assert.equal(list.transcriptRows(running, {})[1].item.id, 'live', '尚无过程块时继续复用思考中状态');
  running[0].items[0].status = 'complete';
  assert.equal(list.transcriptRows(running, {})[0].expanded, false);
  const plan = { id: 'plan', type: 'plan_approval', node_id: 'n', run_id: 'r', status: 'awaiting_approval' };
  for (const status of ['running', 'complete']) {
    const process = { id: 'with-plan', type: 'assistant_process', node_id: 'n', run_id: 'r', status };
    const groups = list.groupTranscriptItems([process, plan], []);
    const collapsed = list.transcriptRows(groups, { [`fold:with-plan:${status === 'running'}`]: false });
    assert.deepEqual(collapsed.map(row => row.key), ['fold:with-plan', plan.id], '待审批的计划不随处理过程收起');
  }
  const distinctRuns = list.groupTranscriptItems([
    ...compactGroups[0].items,
    { id: 'next-run-process', type: 'assistant_process', node_id: item.node_id, run_id: 'another-run' },
  ], []);
  assert.equal(distinctRuns.length, 2, '同节点的不同运行不能合并');
  for (const [inputStatus, processStatus] of [
    ['accepted', 'running'], ['applied', 'running'], ['applied', 'complete'], ['unapplied', 'stopped'],
  ]) {
    const processItem = (id) => ({ id, type: 'assistant_process', node_id: 'n', run_id: 'r',
      status: processStatus, duration_ms: 12000, blocks: [] });
    const user = { id: 'question', type: 'user_message', node_id: 'n', content: '原始问题' };
    const guides = [1, 2].map(index => ({ id: `guide-${index}`, type: 'user_message', node_id: 'n',
      input_status: inputStatus, content: `补充要求 ${index}` }));
    const notification = { id: 'notice', type: 'task_notification', node_id: 'n',
      source_run_id: 'child', delivery_run_id: 'r', status: 'delivered' };
    const relay = { ...processItem('relay'), blocks: [{ id: 'relay-text', type: 'content',
      content: '**侧边对话转达**\n\n保留原始约束', streaming: false }] };
    const processItems = [processItem('before'), ...guides, processItem('after'), relay, notification];
    const answer = { id: 'answer', type: 'assistant_answer', node_id: 'n', content: '最终回答' };
    const inputGroups = list.groupTranscriptItems([user, ...processItems, answer], []);
    assert.deepEqual(inputGroups.map(group => group.kind), ['single', 'process', 'single'],
      '引导、侧栏转达和投递给当前运行的通知不能拆开过程分组');
    assert.deepEqual(inputGroups[1].items, processItems, '引导状态、通知内容与原始顺序完整保留');
    assert.equal(inputGroups[1].duration, 12000);
    const expandedInputRows = list.transcriptRows(inputGroups, { [`fold:before:${processStatus === 'running'}`]: true });
    assert.equal(expandedInputRows.filter(row => row.kind === 'fold').length, 1);
    assert.deepEqual(expandedInputRows.filter(row => row.item?.input_status).map(row => row.item.id),
      guides.map(guide => guide.id), '展开时仍按原位显示每条引导');
    const collapsedInputRows = list.transcriptRows(inputGroups, { [`fold:before:${processStatus === 'running'}`]: false });
    assert.deepEqual(collapsedInputRows.map(row => row.key), ['question', 'fold:before', 'answer']);
    for (const boundary of [
      { ...guides[0], input_status: undefined }, { ...guides[0], node_id: 'other' },
    ]) {
      const boundaryGroups = list.groupTranscriptItems([processItem('before'), boundary, processItem('after')], []);
      assert.deepEqual(boundaryGroups.map(group => group.kind), ['process', 'single', 'process'],
        '普通用户消息和其他节点的引导仍是独立边界');
    }
    const notificationGroups = list.groupTranscriptItems([notification, processItem('after')], [
      { id: 'pending', runId: 'r', content: '发送中的问题' },
    ]);
    assert.deepEqual(notificationGroups.map(group => group.kind), ['pending', 'process'],
      '投递通知在过程项之前到达时也按目标运行归组，发送中的问题仍在过程前');
    const unrelatedNotification = list.groupTranscriptItems([
      processItem('before'), { ...notification, delivery_run_id: 'other-run' }, processItem('after'),
    ], []);
    assert.equal(unrelatedNotification.length, 3, '不同运行的通知不能并入当前运行');
  }
  const progress = renderToStaticMarkup(React.createElement(renderer.TranscriptItemRenderer, {
    item: { type: 'run_status', status: 'running', message: '正在生成剪枝摘要' },
  }));
  assert.match(progress, /正在生成剪枝摘要/);
  assert.match(progress, /animate-spin/);

  const originalNow = Date.now;
  let now = 132_000;
  Date.now = () => now;
  try {
    const statusItem = {
      type: 'run_status', status: 'running',
      provider_status: { phase: 'retry_wait', started_at: 100, retry_count: 2, error_code: '503' },
    };
    const renderStatus = (item) => renderToStaticMarkup(React.createElement(renderer.TranscriptItemRenderer, { item, onRetry: () => {} }));
    const waiting = renderStatus(statusItem);
    for (const text of ['等待重试', '已等待 32 秒', '错误码 503', '已重试 2 次']) assert.ok(waiting.includes(text), text);
    now = 135_000;
    assert.ok(renderStatus(statusItem).includes('已等待 35 秒'), '等待时长必须使用服务端起点，重新挂载不能归零');
    const retrying = { ...statusItem, provider_status: { ...statusItem.provider_status, phase: 'retrying', retry_count: 3, started_at: 135 } };
    assert.equal(renderStatus(retrying), '', '发起重试后立即收起卡片');
    now = 140_000;
    const waitingAgain = renderStatus({ ...retrying, provider_status: { ...retrying.provider_status, phase: 'waiting' } });
    for (const text of ['供应商无响应', '已等待 5 秒', '已重试 3 次']) assert.ok(waitingAgain.includes(text), text);
    assert.equal(renderStatus({ ...retrying, provider_status: { ...retrying.provider_status, phase: 'active' } }), '');
    treeNodes.push({ id: 'answer-node', parent_id: 'user-node', user_content: '原始消息' }, { id: 'user-node' });
    const failed = renderStatus({
      ...statusItem, node_id: 'answer-node', run_id: 'run-1', status: 'error', message: '供应商响应超时',
      provider_status: { ...statusItem.provider_status, phase: 'error', error_code: 'TIMEOUT' },
    });
    assert.ok(failed.includes('错误码 TIMEOUT'));
    assert.ok(failed.includes('已重试 2 次'));
    assert.match(failed, /aria-label="重试"/);
    assert.doesNotMatch(failed, /已等待|animate-spin/);
    assert.doesNotMatch(renderStatus({ ...statusItem, node_id: 'answer-node', status: 'stopped' }), /aria-label="重试"/);
    assert.doesNotMatch(renderStatus({ ...statusItem, node_id: 'unknown', status: 'error' }), /aria-label="重试"/);
  } finally {
    Date.now = originalNow;
  }
}

testAssistantProcessUsesTypedBlocksOnly();
testRunTerminalStatusHasSingleRenderer();
testAnswerTimeComesFromEachMessageInsteadOfSharedNode();
testPruneSummaryHasItsOwnExpandableMarkerOutsideProcessFold();

console.log('assistantProcessItem tests passed');
