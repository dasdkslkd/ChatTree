const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');

const mainPage = fs.readFileSync(path.join(__dirname, '../src/pages/MainPage.tsx'), 'utf8');
const indexCss = fs.readFileSync(path.join(__dirname, '../src/index.css'), 'utf8');
const projectStorage = fs.readFileSync(path.join(__dirname, '../src/utils/projectStorage.ts'), 'utf8');

function testMainPageHasAccessibleResizeSeparators() {
  assert.match(mainPage, /aria-label="调整左侧栏宽度"/);
  assert.match(mainPage, /aria-label="调整右侧栏宽度"/);
  assert.match(mainPage, /role="separator"/);
  assert.match(mainPage, /onPointerDown=\{\(event\) => beginSidebarResize\(event, 'left'\)\}/);
  assert.match(mainPage, /onPointerDown=\{\(event\) => beginSidebarResize\(event, 'right'\)\}/);
}

function testResizeHandlesHaveDedicatedStyles() {
  assert.match(indexCss, /\.sidebar-resize-handle/);
  assert.match(indexCss, /\.sidebar-resize-handle-left/);
  assert.match(indexCss, /\.sidebar-resize-handle-right/);
  assert.match(indexCss, /\.is-sidebar-resizing/);
}

function testVisibleResizeRuleSpansFullPanelHeight() {
  const visibleRule = indexCss.match(/\.sidebar-resize-handle::after\s*\{[^}]+\}/)?.[0] || '';
  assert.match(visibleRule, /top:\s*0;/);
  assert.match(visibleRule, /bottom:\s*0;/);
}

function testRightPanelUsesOneWidthAcrossViews() {
  assert.doesNotMatch(mainPage, /rightPanelView === 'side'\s*\?\s*rightSidePanelWidth\s*:\s*rightOutlinePanelWidth/);
  assert.doesNotMatch(mainPage, /rightOutlinePanelWidth|rightSidePanelWidth/);
  assert.match(mainPage, /rightPanelWidth/);
  assert.match(mainPage, /PROFILE_RIGHT_PANEL_STORAGE_KEY/);
}

function testEveryMainPagePersistenceKeyIsProfileScoped() {
  assert.match(mainPage, /const PROFILE_ID = getProfileContext\(\)\.profileId;/);
  for (const key of [
    'LEFT_SIDEBAR_STORAGE_KEY',
    'RIGHT_PANEL_STORAGE_KEY',
  ]) {
    assert.match(
      mainPage,
      new RegExp(`profileStorageKey\\(PROFILE_ID, ${key}\\)`),
      `${key} must be scoped by the immutable route Profile`,
    );
  }
  assert.match(projectStorage, /const PROFILE_ID = getProfileContext\(\)\.profileId;/);
  assert.match(
    projectStorage,
    /profileStorageKey\(PROFILE_ID, logicalKey\)/,
    '项目状态存储键必须按当前连接配置隔离',
  );
  assert.match(projectStorage, /localStorage\.getItem\(profileStorageKey\(PROFILE_ID, logicalKey\)\)/);
  assert.match(projectStorage, /localStorage\.setItem\(profileStorageKey\(PROFILE_ID, logicalKey\),/);
  for (const key of [
    'PROFILE_LEFT_SIDEBAR_STORAGE_KEY',
    'PROFILE_RIGHT_PANEL_STORAGE_KEY',
  ]) {
    assert.match(
      mainPage,
      new RegExp(`readStoredSidebarWidth\\(getBrowserStorage\\(\\),\\s*${key},`),
    );
    assert.match(mainPage, new RegExp(`storageKey:\\s*${key}`));
    assert.match(
      mainPage,
      new RegExp(`writeStoredSidebarWidth\\(\\s*getBrowserStorage\\(\\),\\s*${key},`),
    );
  }
  assert.doesNotMatch(
    mainPage,
    /(?:getItem|setItem)\(PROJECT_ORDER_STORAGE_KEY/,
  );
  assert.doesNotMatch(
    projectStorage,
    /(?:getItem|setItem)\(PROJECT_ORDER_STORAGE_KEY/,
  );
}

function testCommandOutputKeepsFullTextInVirtualList() {
  const ts = require('typescript');
  const React = require('react');
  const { renderToStaticMarkup } = require('react-dom/server');
  const source = fs.readFileSync(path.join(__dirname, '../src/components/CommandOutput.tsx'), 'utf8');
  const compiled = ts.transpileModule(source, {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022, jsx: ts.JsxEmit.ReactJSX },
    fileName: 'CommandRunBody.tsx',
  }).outputText;
  const loaded = { exports: {} };
  let viewport;
  const load = (request) => request === 'react-virtuoso' ? {
    Virtuoso: (props) => {
      viewport = props;
      return React.createElement('div', null, props.data.slice(0, 2).map((line, index) =>
        React.createElement(React.Fragment, { key: index }, props.itemContent(index, line))));
    },
  } : require(request);
  new Function('module', 'exports', 'require', compiled)(loaded, loaded.exports, load);
  let elementCount;
  const cases = [1, 3000].map((lines) => ({
    stdout: '标准输出\t<原文> & "引号"🙂\r\n'.repeat(lines) + '长单行'.repeat(lines * 7),
    stderr: '标准错误\r\n末尾',
  }));
  cases.push({ stdout: '', stderr: '标准错误\r下一行\n\r\n' }, { stdout: '单行'.repeat(20000), stderr: '' });
  for (const { stdout, stderr } of cases) {
    const html = renderToStaticMarkup(React.createElement(loaded.exports.CommandOutput, { stdout, stderr }));
    const expectedText = [stdout && `$ stdout\n${stdout}`, stderr && `$ stderr\n${stderr}`]
      .filter(Boolean).join('\n').replace(/\r\n|\r/g, '\n');
    assert.equal(viewport.data.join('\n'), expectedText,
      '虚拟列表应持有完整输出，保留空行、制表符和特殊字符');
    assert.equal(viewport.fixedItemHeight, 18, '日志行不折行，使用固定行高');
    const expected = renderToStaticMarkup(React.createElement('pre', null, expectedText.split('\n')[1]));
    assert.equal([...html.matchAll(/<pre[^>]*>([\s\S]*?)<\/pre>/g)][1][1], expected.slice(5, -6));
    const count = html.match(/<[a-z][^>]*>/g).length;
    elementCount ??= count;
    assert.equal(count, elementCount, '输出组件应交给现有虚拟列表按可见范围渲染');
  }
  const previousAnimationFrame = globalThis.requestAnimationFrame;
  const frames = [];
  globalThis.requestAnimationFrame = (callback) => { frames.push(callback); return frames.length; };
  try {
    for (const [scrollHeight, clientHeight] of [[2000, 200], [20000, 1000]]) {
      const scroller = { scrollHeight, clientHeight, scrollTop: scrollHeight - clientHeight };
      viewport.scrollerRef(scroller);
      viewport.onScroll({ currentTarget: scroller });
      scroller.scrollHeight += clientHeight;
      viewport.totalListHeightChanged();
      frames.shift()();
      assert.equal(scroller.scrollTop, scroller.scrollHeight, '底部新增日志后交给浏览器定位实际底部');
      scroller.scrollTop = scroller.scrollHeight - clientHeight;
      viewport.onScroll({ currentTarget: scroller });
      viewport.totalListHeightChanged();
      scroller.scrollTop -= clientHeight;
      viewport.onScroll({ currentTarget: scroller });
      const historyTop = scroller.scrollTop;
      frames.shift()();
      assert.equal(scroller.scrollTop, historyTop, '待执行的贴底回调应尊重用户最新的上翻状态');
      scroller.scrollTop = scroller.scrollHeight - clientHeight;
      viewport.onScroll({ currentTarget: scroller });
      scroller.scrollHeight += clientHeight;
      viewport.totalListHeightChanged();
      frames.shift()();
      assert.equal(scroller.scrollTop, scroller.scrollHeight, '回到底部后恢复跟随');
    }
  } finally {
    if (previousAnimationFrame === undefined) delete globalThis.requestAnimationFrame;
    else globalThis.requestAnimationFrame = previousAnimationFrame;
  }
}

function main() {
  testMainPageHasAccessibleResizeSeparators();
  testResizeHandlesHaveDedicatedStyles();
  testVisibleResizeRuleSpansFullPanelHeight();
  testRightPanelUsesOneWidthAcrossViews();
  testEveryMainPagePersistenceKeyIsProfileScoped();
  testCommandOutputKeepsFullTextInVirtualList();
  console.log('sidebarResizeIntegration tests passed');
}

main();
