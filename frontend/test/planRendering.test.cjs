const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');

function read(relativePath) {
  return fs.readFileSync(path.join(__dirname, '..', relativePath), 'utf8');
}

function testPlanRenderingIsTypedAndTopLevel() {
  const renderer = read('src/components/transcript/TranscriptItemRenderer.tsx');
  const process = read('src/components/transcript/items/AssistantProcessItem.tsx');
  const timeline = read('src/components/transcript/items/AssistantProcessTimeline.tsx');
  const transcriptItems = read('src/utils/transcriptItems.ts');

  assert.match(renderer, /PlanQuestionCard/);
  assert.match(renderer, /PlanApprovalCard/);
  const removedCard = ['Plan', 'Card', 'Item'].join('');
  assert.doesNotMatch(process, new RegExp(`${removedCard}|item\\.props\\?\\.timeline`));
  assert.doesNotMatch(timeline, new RegExp(removedCard));
  assert.doesNotMatch(transcriptItems, /rawType|plan_card/);
  const list = read('src/components/transcript/TranscriptList.tsx');
  assert.match(read('src/pages/MainPage.tsx'), /normalizeTranscriptItems\(next\.items\)/);
  assert.doesNotMatch(list, /normalizeTranscriptItems/);
  assert.doesNotMatch(list, /mergeNodeProcessItems|processByNode/);
  assert.doesNotMatch(list, /compact_with_next_answer|compact_after_process/);
  assert.doesNotMatch(timeline, /allowProcessOnly: true/);
}

function testPlanCardsUseDirectDtoFields() {
  const question = read('src/components/transcript/items/PlanQuestionCard.tsx');
  const approval = read('src/components/transcript/items/PlanApprovalCard.tsx');

  assert.match(question, /item\.questions/);
  assert.match(question, /entry\.options/);
  assert.match(question, /item\.answers/);
  assert.match(approval, /item\.plan/);
  assert.match(approval, /item\.feedback/);
}

testPlanRenderingIsTypedAndTopLevel();
testPlanCardsUseDirectDtoFields();
console.log('plan rendering tests passed');

const React = require('react');
const ts = require('typescript');
const { test } = require('node:test');

test('计划卡片直接提交批注，等待期间禁用操作，历史卡片保留结果', async () => {
  let feedbackDraft = '';
  const filename = path.join(__dirname, '../src/components/transcript/items/PlanApprovalCard.tsx');
  const module = { exports: {} };
  const compiled = ts.transpileModule(fs.readFileSync(filename, 'utf8'), {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022, jsx: ts.JsxEmit.ReactJSX },
    fileName: filename,
  }).outputText;
  const imports = {
    '@/lib/utils': { cn: (...classes) => classes.filter(Boolean).join(' ') },
    '../../MarkdownContent': { default: () => null },
  };
  new Function('require', 'module', 'exports', compiled)(name => name in imports ? imports[name] : require(name), module, module.exports);
  const item = { id: 'plan-approval:call-1', status: 'awaiting_approval', plan: '实施方案', feedback: null };
  const rejected = [], approved = [];
  const render = (props = {}) => {
    return module.exports.PlanApprovalCard({ item, expanded: true, onExpandedChange() {}, feedbackDraft,
      onFeedbackDraftChange: value => { feedbackDraft = value; },
      onRejectPlan: (...args) => rejected.push(args), onApprovePlan: value => approved.push(value), ...props });
  };
  const find = (element, predicate) => {
    if (!React.isValidElement(element)) return null;
    if (predicate(element)) return element;
    for (const child of React.Children.toArray(element.props.children)) {
      const found = find(child, predicate);
      if (found) return found;
    }
    return null;
  };
  const button = (tree, label) => find(tree, element => element.type === 'button' && React.Children.toArray(element.props.children).includes(label));
  let tree = render();
  assert.equal(button(tree, '提交修改意见').props.disabled, true);
  find(tree, element => element.type === 'textarea').props.onChange({ target: { value: '  只保留最小实现\n先模拟执行  ' } });
  tree = render();
  await button(tree, '提交修改意见').props.onClick();
  assert.deepEqual(rejected, [[item, '只保留最小实现\n先模拟执行']]);
  button(tree, '接受计划').props.onClick();
  assert.deepEqual(approved, [item]);
  tree = render({ planActionPending: 'reject' });
  assert.equal(find(tree, element => element.type === 'textarea').props.disabled, true);
  assert.equal(button(tree, '提交修改意见').props.disabled, true);
  for (const status of ['rejected', 'approved', 'cancelled', 'superseded']) {
    tree = render({ item: { ...item, status, feedback: '只保留最小实现' } });
    assert.equal(find(tree, element => element.type === 'textarea'), null);
    assert.equal(button(tree, '接受计划'), null);
    assert.equal(button(tree, '提交修改意见'), null);
    if (status === 'cancelled') {
      assert.ok(find(tree, element => element.type === 'span' && element.props.children[1] === '已取消'));
    }
  }
});
