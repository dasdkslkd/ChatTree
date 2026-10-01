const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { test } = require('node:test');
const ts = require('typescript');

const readSource = (file) => ts.createSourceFile(file,
  fs.readFileSync(path.join(__dirname, file), 'utf8'), ts.ScriptTarget.Latest, true, ts.ScriptKind.TSX);
const page = readSource('../src/pages/MainPage.tsx');
const list = readSource('../src/components/transcript/TranscriptList.tsx');

// 执行生产回调，只替换滚动容器和虚拟列表边界。
function loadCallback(source, name, bindings) {
  const expressions = [];
  function visit(node) {
    if (ts.isVariableDeclaration(node) && node.name.getText(source) === name) {
      expressions.push(node.initializer.arguments[0]);
    }
    if (ts.isJsxAttribute(node) && node.name.getText(source) === name) {
      expressions.push(node.initializer.expression);
    }
    ts.forEachChild(node, visit);
  }
  visit(source);
  assert.equal(expressions.length, 1, `应唯一定位 ${name}`);
  const compiled = ts.transpileModule(`const callback = ${expressions[0].getText(source)};`, {
    compilerOptions: { target: ts.ScriptTarget.ES2022 },
  }).outputText;
  return new Function(...Object.keys(bindings), `${compiled}; return callback;`)(...Object.values(bindings));
}

test('消息、异步内容和底部留白完成测量后，使用最新跟随状态贴底', () => {
  const calls = [];
  const autoScrollRef = { current: true };
  const followOutput = loadCallback(page, 'followOutput', { autoScrollRef });
  const scrollToBottom = loadCallback(list, 'scrollToBottom', {
    virtuoso: { current: { scrollToIndex: (location) => calls.push(location) } },
  });
  const heightChanged = loadCallback(list, 'totalListHeightChanged', { followOutput, scrollToBottom });
  heightChanged(600);
  assert.deepEqual(calls, [{ index: 'LAST', align: 'end' }]);

  autoScrollRef.current = false;
  heightChanged(800);
  assert.equal(calls.length, 1, '上翻阅读期间内容增高不能拉回底部');

  autoScrollRef.current = true;
  heightChanged(900);
  heightChanged(1000);
  assert.equal(calls.length, 3, '无需重新创建回调，手动回到底部后即可恢复跟随');
});

test('手动滚动离开或返回底部时更新跟随状态', () => {
  const container = { scrollTop: 600, scrollHeight: 1600, clientHeight: 400 };
  const historyRef = { current: container };
  const autoScrollRef = { current: true };
  const buttons = [];
  const isAtBottom = loadCallback(page, 'isAtBottom', { historyRef });
  const handleScroll = loadCallback(page, 'handleScroll', {
    historyRef, autoScrollRef, isAtBottom,
    previousScrollTopRef: { current: 1000 }, scrollTimeoutRef: { current: null },
    setIsScrolling() {}, setShowScrollToBottom: (value) => buttons.push(value),
    loadOlderTranscript() {}, clearTimeout() {}, window: { setTimeout: () => 1 },
  });
  handleScroll();
  assert.equal(autoScrollRef.current, false);
  assert.equal(buttons.at(-1), true);

  container.scrollTop = 1200;
  handleScroll();
  assert.equal(autoScrollRef.current, true);
  assert.equal(buttons.at(-1), false);
});

test('发送消息和点击贴底按钮使用的滚底回调先恢复跟随，再定位末条消息', () => {
  const autoScrollRef = { current: false };
  const calls = [];
  const scrollToBottom = loadCallback(page, 'scrollToBottom', {
    autoScrollRef,
    historyListRef: { current: { scrollToBottom: () => calls.push(autoScrollRef.current) } },
  });
  scrollToBottom();
  assert.deepEqual(calls, [true]);
});
