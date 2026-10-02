const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const ts = require('typescript');
const React = require('react');
const { renderToStaticMarkup } = require('react-dom/server');
const { test } = require('node:test');

function load(relative, imports) {
  const filename = path.join(__dirname, '..', relative);
  const compiled = ts.transpileModule(fs.readFileSync(filename, 'utf8'), {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022, jsx: ts.JsxEmit.ReactJSX },
    fileName: filename,
  }).outputText;
  const module = { exports: {} };
  new Function('require', 'module', 'exports', compiled)((name) => name in imports ? imports[name] : require(name), module, module.exports);
  return module.exports;
}

function harness(getToolResult = async () => ({ diff_before: {} }), diff = async () => ({ patch: '', is_git_repository: true })) {
  const states = [], effects = [], pending = [];
  let cursor = 0;
  const hooks = {
    ...React,
    useState(initial) {
      const index = cursor++;
      if (!(index in states)) states[index] = typeof initial === 'function' ? initial() : initial;
      return [states[index], (value) => { states[index] = typeof value === 'function' ? value(states[index]) : value; }];
    },
    useMemo: (callback) => callback(),
    useEffect(callback, deps) {
      const index = cursor++;
      if (!effects[index] || deps.some((value, offset) => value !== effects[index].deps[offset])) {
        pending.push(() => {
          effects[index]?.cleanup?.();
          effects[index] = { deps, cleanup: callback() };
        });
      }
    },
  };
  const messageApi = { getToolResult };
  const formatting = load('src/components/transcript/items/toolCallFormatting.ts', {});
  require.extensions['.ts'] = (module, filename) => module._compile(ts.transpileModule(fs.readFileSync(filename, 'utf8'), { compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 }, fileName: filename }).outputText, filename);
  const transcript = require('../src/utils/transcriptItems.ts');
  const files = load('src/components/transcript/items/FileDiffView.tsx', { react: hooks, '../../../api/message': { messageApi }, './toolCallFormatting': formatting });
  const select = load('src/components/ui/select.tsx', { '@/lib/utils': load('src/lib/utils.ts', {}) });
  const panel = load('src/components/ReviewPanel.tsx', {
    './ui/select': select,
    react: hooks, '../api/message': { messageApi }, '../api/files': { filesApi: { diff } },
    './transcript/items/FileDiffView': files, './transcript/items/toolCallFormatting': formatting, '../utils/transcriptItems': transcript,
  });
  const render = (component, props) => {
    cursor = 0;
    const element = component(props);
    while (pending.length) pending.shift()();
    return element;
  };
  return { ...files, ...panel, ...formatting, ...transcript, render, messageApi, hooks };
}

const settled = () => new Promise((resolve) => setImmediate(resolve));
const user = (node_id) => ({ type: 'user_message', node_id });
const processItem = (node_id, ids, status = 'complete') => ({
  type: 'assistant_process', node_id, status,
  blocks: ids.map((tool_result_id) => ({ type: 'tool_call', tool_name: 'edit', status: 'complete', tool_result_id })),
});

function findElement(element, predicate) {
  if (!React.isValidElement(element)) return null;
  if (predicate(element)) return element;
  for (const child of React.Children.toArray(element.props.children)) {
    const found = findElement(child, predicate);
    if (found) return found;
  }
  return null;
}

test('局部差异只显示变更附近上下文，准确统计空行并显示双行号', () => {
  const h = harness();
  const before = Array.from({ length: 1000 }, (_, index) => `原始行 ${index + 1}\n`).join('');
  const after = before.replace('原始行 500\n', '修改行\n\n');
  const diffs = h.snapshotDiffs({ '目录/文件.py': { before, after, existed: true } });
  assert.deepEqual(h.diffStats(diffs), { added: 2, removed: 1 });
  const html = renderToStaticMarkup(React.createElement(h.FileDiff, { diff: diffs[0] }));
  assert.ok(html.includes('原始行 500') && html.includes('修改行'));
  assert.ok(!html.includes('原始行 1<') && !html.includes('原始行 1000'));
  assert.ok(html.includes('行未修改') && html.includes('tc-diff-number'));
  assert.ok(!html.includes('回退'));
});

test('创建文件参数预览保留完整内容，包含原先截断位置之后的末行', () => {
  const h = harness();
  const content = '新增内容\n'.repeat(4000) + '末行验证\n';
  const html = renderToStaticMarkup(h.render(h.FileDiffView, { path: '新文件.py', args: { operation: 'create', content } }));
  assert.ok(html.includes('末行验证'));
  assert.ok(html.includes('+4001'));
});

test('工具直接读取完整差异附件，不依赖原始结果切片，支持多文件', async () => {
  const requests = [];
  const h = harness(async (...args) => {
    requests.push(args);
    return { content: '{', next_offset: 1, diff_before: {
      'a.py': { before: 'old\n', after: 'new\n', existed: true },
      'b.py': { before: '', after: 'second\n', existed: false },
    } };
  });
  const props = { path: '', toolResultId: 'result', conversationId: 'conv', args: {} };
  h.render(h.FileDiffView, props);
  await settled();
  const html = renderToStaticMarkup(h.render(h.FileDiffView, props));
  assert.deepEqual(requests, [['conv', 'result', 0, 1]]);
  assert.ok(html.includes('a.py') && html.includes('b.py') && html.includes('second'));
  assert.ok(!html.includes('<pre'));
});

test('上一轮按已结束的用户轮次选取，当前运行和旧轮次不会混入', () => {
  const h = harness();
  const items = [user('first'), processItem('first', ['first']), user('second'), processItem('second', ['second']), user('active'), processItem('active', ['active'], 'running')];
  assert.deepEqual(h.getLastTurnToolResultIds(items), ['second']);
  items.push(user('no-change'), { type: 'assistant_answer', node_id: 'no-change' });
  assert.deepEqual(h.getLastTurnToolResultIds(items), []);
});

test('上一轮将同文件连续编辑合并成净差异，内容流更新不会重复读取', async () => {
  const entries = {
    first: { 'app.py': { before: 'before\n', after: 'middle\n', existed: true } },
    second: { 'app.py': { before: 'middle\n', after: 'final\n', existed: true } },
  };
  const requests = [];
  const h = harness(async (_conversation, id) => { requests.push(id); return { diff_before: entries[id] }; });
  const props = { conversationId: 'conv', items: [user('turn'), processItem('turn', ['first', 'second'])], roots: ['/repo'] };
  h.render(h.ReviewPanel, props);
  await settled();
  const html = renderToStaticMarkup(h.render(h.ReviewPanel, props));
  assert.ok(html.includes('before') && html.includes('final'));
  assert.ok(!html.includes('middle'));
  h.render(h.ReviewPanel, { ...props, items: [...props.items, { type: 'assistant_answer', node_id: 'turn', content: '继续文字' }] });
  await settled();
  assert.deepEqual(requests, ['first', 'second']);
});

test('未提交修改切换后读取工作区差异，刷新重新读取', async () => {
  const requests = [];
  const h = harness(undefined, async (root) => {
    requests.push(root);
    return { path: root, is_git_repository: true, patch: 'diff --git a/app.py b/app.py\n--- a/app.py\n+++ b/app.py\n@@ -1 +1 @@\n-old\n+new\n' };
  });
  const props = { conversationId: 'conv', items: [], roots: ['/repo'] };
  let tree = h.render(h.ReviewPanel, props);
  findElement(tree, (element) => typeof element.props.onValueChange === 'function').props.onValueChange('uncommitted');
  h.render(h.ReviewPanel, props);
  await settled();
  tree = h.render(h.ReviewPanel, props);
  const html = renderToStaticMarkup(tree);
  assert.ok(html.includes('/repo/') && html.includes('app.py') && html.includes('new'));
  assert.deepEqual(requests, ['/repo']);
  findElement(tree, (element) => element.props['aria-label'] === '刷新审查').props.onClick();
  h.render(h.ReviewPanel, props);
  await settled();
  assert.deepEqual(requests, ['/repo', '/repo']);
});
