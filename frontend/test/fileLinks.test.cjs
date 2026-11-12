const assert = require('node:assert/strict');
const test = require('node:test');
const fs = require('node:fs');
const path = require('node:path');
const ts = require('typescript');

const sourceRoot = path.join(__dirname, '../src');

function transpile(relativePath) {
  const source = fs.readFileSync(path.join(sourceRoot, relativePath), 'utf8');
  return ts.transpileModule(source, {
    compilerOptions: {
      module: ts.ModuleKind.CommonJS,
      target: ts.ScriptTarget.ES2022,
      jsx: ts.JsxEmit.React,
      esModuleInterop: true,
      importsNotUsedAsValues: ts.ImportsNotUsedAsValues.Remove,
    },
    fileName: path.basename(relativePath),
  }).outputText;
}

function createMockReact() {
  const createElement = (type, props, ...children) => ({
    type,
    props: props || {},
    children: children.flat(),
  });
  const cloneElement = (element, config) => ({
    type: element.type,
    props: { ...element.props, ...config },
  });
  return { createElement, cloneElement };
}

function loadModule(relativePath, requireMock) {
  const transpiled = transpile(relativePath);
  const moduleObj = { exports: {} };
  const fn = new Function('module', 'exports', 'require', 'React', transpiled);
  fn(moduleObj, moduleObj.exports, requireMock, createMockReact());
  return moduleObj.exports;
}

function loadFileLinkDetection() {
  return loadModule('utils/fileLinkDetection.ts', () => {
    throw new Error('unexpected require in fileLinkDetection');
  });
}

function loadFileLinks(currentConversation = null) {
  const detection = loadFileLinkDetection();
  const opened = [];
  const requireMock = (name) => {
    if (name === 'react') return createMockReact();
    if (name === 'sonner') return { toast: { error: () => {}, success: () => {}, info: () => {}, warning: () => {}, message: () => {}, loading: () => {}, dismiss: () => {} } };
    if (name === './errorHistory') return { recordError: () => {} };
    if (name === '@/utils/toast') return { toast: { error: () => {} } };
    if (name === '../../api/errors') return { getApiErrorMessage: (_error, fallback) => fallback };
    if (name === '../../api/files') {
      return { filesApi: { open: async (p) => { opened.push(p); return { path: p }; } } };
    }
    if (name === '../../store/conversationStore') {
      return { useConversationStore: { getState: () => ({ currentConversation }) } };
    }
    if (name === '../../utils/fileLinkDetection') return detection;
    throw new Error(`unexpected require: ${name}`);
  };
  return { ...loadModule('components/markdown/fileLinks.tsx', requireMock), opened };
}


const { findLinkRanges, filePathFromHref, isFilePath, FILE_LINK_PREFIX } = loadFileLinkDetection();

test('正文路径和网址按完整边界识别，标点不进入目标', () => {
  for (const [text, expected] of [
    ['见 D:\\Workspace\\ChatTree\\main.py 文件', ['D:\\Workspace\\ChatTree\\main.py']],
    ['C:/a.txt 与 /etc/hosts 和 ~/docs/a.md', ['C:/a.txt', '/etc/hosts', '~/docs/a.md']],
    ['docs/a.md, ../b.txt; ./文件.txt。', ['docs/a.md', '../b.txt', './文件.txt']],
    ['见 C:/资料/报告.md 与 docs/说明.md', ['C:/资料/报告.md', 'docs/说明.md']],
    ['(C:/a(b)/c.txt) 和 (docs/a(b).md)', ['C:/a(b)/c.txt', 'docs/a(b).md']],
    ['\\\\server\\share\\a.txt 与 src\\main.py', ['\\\\server\\share\\a.txt', 'src\\main.py']],
    ['https://example.com/a.py?x=1#top', ['https://example.com/a.py?x=1#top']],
    ['HTTPS://example.com/a 与 www.example.com/a', ['HTTPS://example.com/a', 'www.example.com/a']],
    ['见 (https://en.wikipedia.org/wiki/Foo_(bar))。', ['https://en.wikipedia.org/wiki/Foo_(bar)']],
    ['作者在https://example.com/data提供了数据', ['https://example.com/data']],
    ['https://a.com/x, https://b.com/y', ['https://a.com/x', 'https://b.com/y']],
    ['main.py 3.10/3.11 DOI:10.1016/j.jfineco.2024.103870', []],
    ['ftp://server/docs/a.txt data/{symbol}/{date}/', []],
  ]) {
    const ranges = findLinkRanges(text);
    assert.deepEqual(ranges.map(range => range.value), expected, text);
    for (const [index, range] of ranges.entries()) {
      assert.equal(text.slice(range.start, range.end), range.value);
      if (index) assert.ok(ranges[index - 1].end <= range.start);
    }
  }
});

test('独立行内代码区分文件目标和命令文字', () => {
  for (const value of ['README.md', '.env', 'D:\\资料\\my report.md', 'docs/my report.md', './LICENSE', '/etc/hosts']) {
    assert.equal(isFilePath(value), true, value);
  }
  for (const value of ['cat docs/readme.md', 'https://example.com/a.md', 'const x = "docs/a.md";', '3.10/3.11']) {
    assert.equal(isFilePath(value), false, value);
  }
});

test('显式文件地址只解码一次，区分文件、网页和锚点', () => {
  for (const [href, expected] of [
    ['file:///C:/docs/a%20b.txt', 'C:/docs/a b.txt'],
    ['file:///home/user/a.txt', '/home/user/a.txt'],
    ['file://server/share/a.txt', '//server/share/a.txt'],
    ['file://localhost/C:/a.txt', 'C:/a.txt'],
    ['C:/资料/a.md', 'C:/资料/a.md'],
    ['docs/a%2520b.md#L12', 'docs/a%20b.md'],
    ['docs/a.md:12:4', 'docs/a.md'],
    ['README.md', 'README.md'],
    ['#top', null], ['//example.com/a', null], ['https://example.com/a', null],
    ['mailto:a@example.com', null], ['javascript:alert(1)', null], ['file:///C:/bad%XX.txt', null],
  ]) assert.equal(filePathFromHref(href), expected, href);
});

function clickLink(element) {
  let prevented = false;
  element.props.onClick({ preventDefault: () => { prevented = true; } });
  assert.equal(prevented, true);
}

test('文件点击优先使用会话工作目录，绝对地址和网络共享保持原样', () => {
  const { FilePathLink, opened } = loadFileLinks({
    workspace: { cwd: 'D:/proj/sub', workspace_roots: ['D:/proj', 'E:/other'] },
  });
  for (const value of ['papers/x.pdf', 'README.md', '../x.md', 'C:\\abs\\x.py', '/home/user/x.txt', '\\\\server\\share\\a.txt', '//server/share/a.txt', '~/a.md']) {
    clickLink(FilePathLink({ path: value }));
  }
  assert.deepEqual(opened, ['D:/proj/sub/papers/x.pdf', 'D:/proj/sub/README.md', 'D:/proj/sub/../x.md', 'C:\\abs\\x.py', '/home/user/x.txt', '\\\\server\\share\\a.txt', '//server/share/a.txt', '~/a.md']);
  const noWorkspace = loadFileLinks(null);
  clickLink(noWorkspace.FilePathLink({ path: 'papers/x.pdf' }));
  assert.deepEqual(noWorkspace.opened, ['papers/x.pdf']);
});

test('文件链接保留标题和显示文字，网页不再在组件中二次截断', () => {
  const { FileOpenLink, FilePathLink } = loadFileLinks();
  const file = FileOpenLink({ href: FILE_LINK_PREFIX + encodeURIComponent('C:/a.txt'), children: '说明', title: '标题', node: {} });
  assert.equal(file.props.path, 'C:/a.txt');
  assert.equal(file.props.title, '标题');
  assert.equal(file.props.node, undefined);
  assert.deepEqual(file.children, ['说明']);
  const label = FilePathLink({ path: 'C:/a.txt', children: '说明', title: '标题' });
  assert.deepEqual(label.children, ['说明']);
  const web = FileOpenLink({ href: 'https://example.com/中文', children: '中文网页', node: {} });
  assert.equal(web.props.href, 'https://example.com/中文');
  assert.equal(web.props.target, '_blank');
  assert.equal(web.props.node, undefined);
  assert.doesNotThrow(() => FileOpenLink({ href: FILE_LINK_PREFIX + '%XX', children: '损坏链接' }));
});

test('长段落保留文本分块和原有属性', () => {
  const { fileLinkComponents } = loadFileLinks();
  const text = `${'长'.repeat(255)}🙂`.repeat(128);
  const element = fileLinkComponents.p({ children: text, className: 'paragraph', node: {} });
  assert.equal(element.props.className, 'paragraph');
  assert.equal(element.props.node, undefined);
  assert.equal(element.children.map(chunk => chunk.children.join('')).join(''), text);
});
