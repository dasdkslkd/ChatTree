const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const ts = require('typescript');
const React = require('react');
const { test } = require('node:test');

const settled = () => new Promise((resolve) => setImmediate(resolve));
const entry = (name, type = 'file', size = 1) => ({ name, type, size });

function harness(filesApi) {
  const slots = [], pending = [], timers = new Map(), listeners = new Set();
  const created = [], revoked = [];
  const objectUrls = {
    createObjectURL(blob) { const url = `blob:preview-${created.length}`; created.push({ blob, url }); return url; },
    revokeObjectURL(url) { revoked.push(url); },
  };
  let cursor = 0, timerId = 0;
  const hooks = {
    ...React,
    useState(initial) {
      const index = cursor++;
      slots[index] ??= { value: typeof initial === 'function' ? initial() : initial };
      return [slots[index].value, (value) => {
        slots[index].value = typeof value === 'function' ? value(slots[index].value) : value;
      }];
    },
    useRef(initial) {
      const index = cursor++;
      slots[index] ??= { current: initial };
      return slots[index];
    },
    useMemo(callback, deps) {
      const index = cursor++;
      if (!slots[index] || deps.some((value, i) => value !== slots[index].deps[i])) {
        slots[index] = { value: callback(), deps };
      }
      return slots[index].value;
    },
    useCallback(callback, deps) { return hooks.useMemo(() => callback, deps); },
    useEffect(callback, deps) {
      const index = cursor++;
      if (!slots[index] || deps.some((value, i) => value !== slots[index].deps[i])) {
        pending.push(() => {
          slots[index]?.cleanup?.();
          slots[index] = { deps, cleanup: callback() };
        });
      }
    },
  };
  const document = {
    hidden: false,
    addEventListener: (_type, listener) => listeners.add(listener),
    removeEventListener: (_type, listener) => listeners.delete(listener),
  };
  function load(relative, imports) {
    const filename = path.join(__dirname, '..', relative);
    const output = ts.transpileModule(fs.readFileSync(filename, 'utf8'), {
      compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022, jsx: ts.JsxEmit.ReactJSX },
      fileName: filename,
    }).outputText;
    const module = { exports: {} };
    new Function('require', 'module', 'exports', 'document', 'setTimeout', 'clearTimeout', 'URL', output)(
      (name) => name === 'react' ? hooks : name in imports ? imports[name] : require(name),
      module, module.exports, document,
      (callback) => { timers.set(++timerId, callback); return timerId; },
      (id) => timers.delete(id),
      objectUrls,
    );
    return module.exports;
  }
  const refresh = load('src/hooks/useFileRefresh.ts', {});
  const imports = {
    '../hooks/useFileRefresh': refresh,
    '../api/files': { filesApi },
    '../api/errors': { getApiErrorMessage: (error) => error.message },
    '../store/themeStore': { useThemeStore: () => 'dark' },
    '@/utils/toast': { toast: { error() {} } },
    './markdown/MarkdownView': { MarkdownView: 'article' },
    './markdown/languages': { SyntaxHighlighter: 'pre' },
    './ui/button': { Button: 'button' },
    './ui/dialog': Object.fromEntries(['Dialog', 'DialogContent', 'DialogDescription', 'DialogFooter', 'DialogHeader', 'DialogTitle'].map((name) => [name, 'div'])),
    './ui/input': { Input: 'input' },
    './ui/text-tooltip': { TextTooltip: 'aside' },
    './FileContextMenu': { FileContextMenu: 'menu' },
  };
  const viewer = load('src/components/FileViewer.tsx', imports);
  const { FileBrowser } = load('src/components/FileBrowser.tsx', { ...imports, './FileViewer': viewer });
  return {
    FileBrowser, ...viewer, ...refresh, timers, listeners, created, revoked,
    render(component, props) {
      cursor = 0;
      const element = component(props);
      while (pending.length) pending.shift()();
      return element;
    },
    async tick() {
      const callbacks = [...timers.values()];
      timers.clear();
      callbacks.forEach((callback) => callback());
      await settled();
    },
    visibility(hidden) { document.hidden = hidden; listeners.forEach((listener) => listener()); },
    dispose() { slots.forEach((slot) => slot.cleanup?.()); slots.length = 0; },
  };
}

function find(element, predicate) {
  if (!React.isValidElement(element)) return null;
  if (predicate(element)) return element;
  for (const child of React.Children.toArray(element.props.children)) {
    const result = find(child, predicate);
    if (result) return result;
  }
  return null;
}

test('目录同步覆盖多根目录和增删改，保留展开、选择及未变节点，不扫描折叠目录', async () => {
  const data = new Map([
    ['/a', [entry('src', 'dir'), entry('closed', 'dir'), entry('old.txt')]],
    ['/a/src', [entry('keep.txt'), entry('drop.txt')]],
    ['/b', []],
  ]);
  const requests = [];
  const h = harness({ list: async (path) => {
    requests.push(path);
    if (!data.has(path)) throw new Error('目录已删除');
    return { entries: data.get(path) };
  } });
  const props = { roots: ['/a', '/b'] };
  const render = () => h.render(h.FileBrowser, props);
  const root = (tree) => find(tree, (el) => el.props.node?.path === '/a');
  render(); await settled();
  let row = root(render());
  row.props.onToggleDir('/a/src'); await settled();
  row = root(render());
  const original = row.props.node.children[0].children[0];
  row.props.onSelect(original);
  render();
  data.set('/a', [entry('src', 'dir'), entry('closed', 'dir'), entry('renamed.txt')]);
  data.set('/a/src', [entry('keep.txt'), entry('created.txt')]);
  data.set('/b', [entry('other.txt')]);
  requests.length = 0;
  await h.tick();
  let tree = render(); row = root(tree);
  assert.deepEqual(requests, ['/a', '/a/src', '/b']);
  assert.equal(row.props.selectedPath, '/a/src/keep.txt');
  assert.deepEqual(row.props.node.children.map((n) => n.name), ['src', 'closed', 'renamed.txt']);
  assert.equal(row.props.node.children[0].expanded, true);
  assert.equal(row.props.node.children[0].children[0], original);
  assert.deepEqual(row.props.node.children[0].children.map((n) => n.name), ['keep.txt', 'created.txt']);
  assert.equal(find(tree, (el) => el.props.node?.path === '/b').props.node.children[0].name, 'other.txt');
  const unchanged = row.props.node;
  await h.tick(); assert.equal(root(render()).props.node, unchanged);
  data.set('/a', [entry('closed', 'dir')]); data.delete('/a/src');
  await h.tick(); assert.deepEqual(root(render()).props.node.children.map((n) => n.name), ['closed']);
  h.dispose();
});

test('面板和页面隐藏时暂停，显示时立即同步，切换根目录丢弃迟到结果', async () => {
  const pending = [];
  const h = harness({ list: (path, signal) => new Promise((resolve) => pending.push({ path, signal, resolve })) });
  let props = { roots: ['/old'], visible: true };
  const render = () => h.render(h.FileBrowser, props);
  render();
  assert.equal(h.timers.size, 0, '请求进行中不启动新一轮');
  props = { roots: ['/new'], visible: true }; render();
  assert.equal(pending[0].signal.aborted, true);
  pending[1].resolve({ entries: [entry('new.txt')] }); await settled();
  pending[0].resolve({ entries: [entry('stale.txt')] }); await settled();
  assert.equal(find(render(), (el) => el.props.node?.path === '/new').props.node.children[0].name, 'new.txt');
  props = { ...props, visible: false }; render();
  await h.tick(); assert.equal(pending.length, 2);
  props = { ...props, visible: true }; render(); assert.equal(pending.length, 3);
  h.visibility(true); assert.equal(pending[2].signal.aborted, true);
  pending[2].resolve({ entries: [] }); await settled();
  await h.tick(); assert.equal(pending.length, 3);
  h.visibility(false); assert.equal(pending.length, 4);
  h.dispose(); assert.equal(pending[3].signal.aborted, true);
  pending[3].resolve({ entries: [] }); await settled();
  assert.equal(h.timers.size, 0); assert.equal(h.listeners.size, 0);
});

test('预览在同一路径、同样大小的内容变化后更新，删除后恢复可重试', async () => {
  let content = 'before', error = false;
  const h = harness({
    list: async () => ({ entries: [entry('notes.txt')] }),
    content: async () => {
      if (error) throw new Error('文件已删除');
      return { content, binary: false, truncated: false };
    },
  });
  const props = { roots: ['/repo'] };
  h.render(h.FileBrowser, props); await settled();
  const row = find(h.render(h.FileBrowser, props), (el) => !!el.props.node);
  row.props.onSelect(row.props.node.children[0]);
  const viewer = find(h.render(h.FileBrowser, props), (el) => el.props.path === '/repo/notes.txt');
  h.dispose();
  const textViewer = viewer.type.type(viewer.props);
  const render = () => h.render(textViewer.type.type, textViewer.props);
  render(); await settled();
  assert.equal(find(render(), (el) => el.type === 'pre').props.children, 'before');
  content = 'after!';
  await h.tick();
  assert.equal(find(render(), (el) => el.type === 'pre').props.children, 'after!');
  error = true;
  await h.tick(); assert.equal(render().props.text, '文件已删除');
  error = false;
  await h.tick(); assert.equal(find(render(), (el) => el.type === 'pre').props.children, 'after!');
  h.dispose();
});

test('图片、网页和文档按格式预览，未变化不重载，替换与卸载释放资源', async () => {
  for (const [name, type, tag] of [['照片.PNG', 'image/png', 'img'], ['网页.html', 'text/html', 'iframe'], ['文档.pdf', 'application/pdf', 'iframe']]) {
    let version = 'v1';
    const source = '<h1>网页内容</h1>' + ' '.repeat(300000);
    const requests = [];
    const h = harness({ preview: async (path, etag) => {
      requests.push({ path, etag });
      return { blob: etag === version ? null : new Blob([source], { type }), etag: version };
    } });
    const props = { name, path: `/repo/${name}`, visible: true };
    const viewer = h.FileViewer.type(props);
    const render = () => h.render(viewer.type, viewer.props);
    render(); await settled(); render();
    const first = find(render(), (el) => el.type === tag);
    assert.ok(first);
    if (type === 'text/html') {
      assert.equal(first.props.sandbox, 'allow-scripts');
      find(render(), (el) => el.props.children === '源码').props.onClick();
      assert.equal(find(render(), (el) => el.type === 'pre').props.children, source);
      find(render(), (el) => el.props.children === '预览').props.onClick();
    }
    await h.tick(); render();
    assert.equal(find(render(), (el) => el.type === tag).props.src, first.props.src);
    assert.equal(requests[1].etag, 'v1');
    assert.equal(h.created.length, 1);
    version = 'v2';
    await h.tick(); render();
    assert.notEqual(find(render(), (el) => el.type === tag).props.src, first.props.src);
    assert.deepEqual(h.revoked, [first.props.src]);
    h.dispose();
    assert.equal(h.revoked.length, 2);
  }
});
