const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const ts = require('typescript');
const React = require('react');
const { test } = require('node:test');

const settled = () => new Promise((resolve) => setImmediate(resolve));
const entry = (name, type = 'file', size = 1) => ({ name, type, size });

function harness(filesApi, extraImports = {}) {
  const slots = [], pending = [], timers = new Map(), listeners = new Set();
  const created = [], revoked = [];
  class ObjectUrls extends URL {
    static createObjectURL(blob) { const url = `blob:preview-${created.length}`; created.push({ blob, url }); return url; }
    static revokeObjectURL(url) { revoked.push(url); }
  }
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
    new Function('require', 'module', 'exports', 'document', 'setTimeout', 'clearTimeout', 'URL', 'ResizeObserver', output)(
      (name) => name === 'react' ? hooks : name in imports ? imports[name] : require(name),
      module, module.exports, document,
      (callback) => { timers.set(++timerId, callback); return timerId; },
      (id) => timers.delete(id),
      ObjectUrls,
      extraImports.ResizeObserver,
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
    './OfficePreview': { OfficePreview: 'office-preview' },
    './PdfPreview': { PdfPreview: 'pdf-preview' },
    ...extraImports,
  };
  const viewer = load('src/components/FileViewer.tsx', imports);
  const office = load('src/components/OfficePreview.tsx', imports);
  const browser = load('src/components/FileBrowser.tsx', { ...imports, './FileViewer': viewer });
  return {
    ...browser, ...viewer, ...office, ...refresh, timers, listeners, created, revoked,
    load: (relative) => load(relative, imports),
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

test('按对话保留已访问的文件浏览器，同项目隔离，隐藏不创建，删除释放', () => {
  const h = harness({});
  const sharedRoots = ['/project'];
  let props = { conversationId: 'a', conversations: ['a', 'b', 'c'].map((id) => ({ id })), roots: sharedRoots, visible: true };
  const render = () => { h.render(h.ConversationFileBrowser, props); return h.render(h.ConversationFileBrowser, props); };
  const session = (tree, id) => tree.props.children[0].find((el) => el.key === id) ?? null;
  const first = session(render(), 'a');
  props = { ...props, conversationId: 'b' };
  let tree = render();
  assert.equal(session(tree, 'a').props.children.type, first.props.children.type);
  assert.equal(session(tree, 'a').props.children.props.roots, sharedRoots);
  assert.equal(session(tree, 'a').props.children.props.visible, false);
  assert.equal(session(tree, 'b').props.children.props.visible, true);
  props = { ...props, conversationId: 'c', roots: ['/other'], visible: false };
  tree = render();
  assert.equal(session(tree, 'c'), null);
  assert.equal(session(tree, 'b').props.children.props.visible, false);
  props = { ...props, visible: true };
  assert.deepEqual(session(render(), 'c').props.children.props.roots, ['/other']);
  props = { ...props, conversationId: 'a', roots: sharedRoots };
  tree = render();
  assert.equal(session(tree, 'a').props.children.props.visible, true);
  assert.equal(session(tree, 'c').props.children.props.visible, false);
  props = { ...props, conversationId: undefined };
  tree = render();
  assert.equal(session(tree, 'a').props.children.props.visible, false);
  assert.equal(tree.props.children[1].type, h.FileBrowser);
  assert.equal(tree.props.children[1].key, JSON.stringify(sharedRoots));
  props = { ...props, conversations: [{ id: 'b' }] };
  tree = render();
  assert.equal(session(tree, 'a'), null);
  assert.equal(session(tree, 'c'), null);
  assert.ok(session(tree, 'b'));
  h.dispose();
});

test('切换标签保留文件实例，只刷新可见文件，关闭标签移除实例', async () => {
  const h = harness({ list: async () => ({ entries: [entry('first.txt'), entry('second.pdf')] }) });
  let props = { roots: ['/repo'], visible: true };
  const render = () => h.render(h.FileBrowser, props);
  const viewer = (tree, path) => find(tree, (el) => el.type === h.FileViewer && el.props.path === path);
  render(); await settled();
  for (const node of find(render(), (el) => !!el.props.node).props.node.children) {
    find(render(), (el) => !!el.props.node).props.onSelect(node);
    render();
  }
  const first = viewer(render(), '/repo/first.txt');
  assert.equal(first.props.visible, false);
  assert.equal(viewer(render(), '/repo/second.pdf').props.visible, true);
  find(render(), (el) => el.type === 'button' && el.props.children?.[0]?.props.children === 'first.txt').props.onClick();
  assert.equal(viewer(render(), '/repo/first.txt').type, first.type);
  assert.equal(viewer(render(), '/repo/first.txt').props.visible, true);
  props = { ...props, visible: false }; render();
  assert.equal(viewer(render(), '/repo/first.txt').props.visible, false);
  assert.equal(viewer(render(), '/repo/second.pdf').props.visible, false);
  props = { ...props, visible: true }; render();
  find(render(), (el) => el.props['aria-label'] === '关闭 first.txt').props.onClick({ stopPropagation() {} });
  assert.equal(viewer(render(), '/repo/first.txt'), null);
  assert.equal(viewer(render(), '/repo/second.pdf').props.visible, true);
  h.dispose();
});

test('对话链接与文件树共用标签，目录可浏览，网页不当文件读取', async () => {
  const h = harness({ list: async () => ({ entries: [entry('notes.txt')] }) });
  const props = { roots: ['/project'], visible: true };
  const render = () => h.render(h.FileBrowser, props);
  const open = (type, path) => { props.request = { type, path }; render(); return render(); };
  open('dir', '/project/docs'); await settled();
  const directory = find(render(), el => el.props.node?.path === '/project/docs');
  directory.props.onSelect(directory.props.node.children[0]);
  assert.ok(find(render(), el => el.type === h.FileViewer && el.props.path === '/project/docs/notes.txt' && el.props.visible));
  const uri = 'https://example.com/guide';
  const web = open('web', uri);
  assert.ok(find(web, el => el.type === 'iframe' && el.props.src === uri));
  assert.equal(find(web, el => el.type === h.FileViewer && el.props.path === uri), null);
  const file = open('file', '/project/docs/notes.txt');
  find(file, el => el.props['aria-label'] === '关闭 notes.txt').props.onClick({ stopPropagation() {} });
  assert.equal(find(render(), el => el.type === h.FileViewer && el.props.path === '/project/docs/notes.txt'), null);
  h.dispose();
});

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

test('系统打开跟随当前文件标签，关闭全部标签后移除入口', async () => {
  const opened = [];
  const h = harness({ list: async () => ({ entries: [entry('a.pdf'), entry('b.txt')] }), open: async (path) => opened.push(path) });
  const props = { roots: ['/repo'] };
  const render = () => h.render(h.FileBrowser, props);
  render(); await settled();
  for (const name of ['a.pdf', 'b.txt']) {
    const row = find(render(), (el) => !!el.props.node);
    row.props.onSelect(row.props.node.children.find((node) => node.name === name));
    find(render(), (el) => el.props['aria-label'] === '在系统应用中打开').props.onClick();
  }
  assert.deepEqual(opened, ['/repo/a.pdf', '/repo/b.txt']);
  for (const name of ['b.txt', 'a.pdf']) find(render(), (el) => el.props['aria-label'] === `关闭 ${name}`).props.onClick({ stopPropagation() {} });
  assert.equal(find(render(), (el) => el.props['aria-label'] === '在系统应用中打开'), null);
  h.dispose();
});

test('文档阅读器复用阅读组件，切换文件取消加载，卸载回收观察器和工作线程', async () => {
  const tasks = [], viewers = [], observers = [];
  class EventBus {
    listeners = new Map();
    on(name, callback, { signal }) {
      this.listeners.set(name, callback);
      signal.addEventListener('abort', () => this.listeners.delete(name));
    }
    dispatch(name, value) { this.listeners.get(name)?.(value); }
  }
  class Viewer {
    constructor(options) { this.options = options; this.pagesCount = 0; viewers.push(this); }
    setDocument(pdf) {
      this.document = pdf;
      this.pagesCount = pdf?.numPages || 0;
      if (pdf) this.options.eventBus.dispatch('pagesinit', {});
    }
    set currentPageNumber(value) { this.page = value; this.options.eventBus.dispatch('pagechanging', { pageNumber: value }); }
    get currentPageNumber() { return this.page; }
    update() {}
  }
  const h = harness({}, {
    'pdfjs-dist/build/pdf.worker.min.mjs?url': { default: '/assets/pdf.worker.mjs' },
    './PdfPreview.css': {}, 'pdfjs-dist/web/pdf_viewer.css': {},
    'pdfjs-dist': { GlobalWorkerOptions: {}, getDocument: (options) => {
      const task = { options, destroyed: 0, destroy() { this.destroyed++; } };
      task.promise = new Promise((resolve, reject) => Object.assign(task, { resolve, reject }));
      tasks.push(task); return task;
    } },
    'pdfjs-dist/web/pdf_viewer.mjs': {
      EventBus, PDFViewer: Viewer,
      PDFLinkService: class { setViewer() {} setDocument() {} },
      PDFFindController: class {}, DownloadManager: class {},
    },
    ResizeObserver: class { constructor() { this.disconnected = false; observers.push(this); } observe() {} disconnect() { this.disconnected = true; } },
  });
  const { PdfPreview } = h.load('src/components/PdfPreview.tsx');
  let props = { blob: new Blob(['first']), url: 'blob:first', name: 'paper.pdf', visible: true };
  const render = () => h.render(PdfPreview, props);
  render(); await settled();
  props = { ...props, blob: new Blob(['second']), url: 'blob:second' };
  render(); await settled();
  assert.equal(tasks[0].destroyed, 1);
  assert.equal(viewers[0].options.abortSignal.aborted, true);
  assert.equal(observers[0].disconnected, true);
  tasks[0].resolve({ numPages: 99 }); tasks[1].resolve({ numPages: 17 }); await settled();
  assert.equal(find(render(), (el) => el.props['aria-label'] === '页码').props.max, 17);
  assert.equal(viewers[1].currentScaleValue, 'page-width');
  const input = find(render(), (el) => el.props['aria-label'] === '页码');
  input.props.onBlur({ currentTarget: { value: '999' } });
  assert.equal(viewers[1].currentPageNumber, 17);
  render(); await settled();
  assert.equal(tasks.length, 2, '普通重绘不重新加载文档');
  props = { ...props, blob: new Blob(['broken']) };
  render(); await settled(); tasks[2].reject(new Error('invalid PDF')); await settled();
  assert.match(find(render(), (el) => el.props.role === 'status').props.children, /无法预览/);
  h.dispose();
  assert.ok(tasks.every((task) => task.destroyed === 1));
  assert.ok(observers.every((observer) => observer.disconnected));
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

test('文件按格式预览，未变化不重载，替换与卸载释放资源', async () => {
  for (const [name, type, tag] of [
    ['照片.PNG', 'image/png', 'img'], ['网页.html', 'text/html', 'iframe'], ['文档.pdf', 'application/pdf', 'pdf-preview'],
    ['音频.MP3', 'audio/mpeg', 'audio'], ['视频.webm', 'video/webm', 'video'],
    ['文字文档.DOCX', 'application/vnd.openxmlformats-officedocument.wordprocessingml.document', 'office-preview'],
    ['演示文稿.pptx', 'application/vnd.openxmlformats-officedocument.presentationml.presentation', 'office-preview'],
  ]) {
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
    const resource = (element) => element.props.blob ?? element.props.src;
    assert.equal(resource(find(render(), (el) => el.type === tag)), resource(first));
    assert.equal(requests[1].etag, 'v1');
    assert.equal(h.created.length, 1);
    version = 'v2';
    await h.tick(); render();
    assert.notEqual(resource(find(render(), (el) => el.type === tag)), resource(first));
    assert.deepEqual(h.revoked, [h.created[0].url]);
    h.dispose();
    assert.equal(h.revoked.length, 2);
  }
});

test('办公文档隔离渲染，替换和卸载取消旧任务，损坏后可随文件更新恢复', async () => {
  const opened = [], containers = [];
  const h = harness({}, {
    '@aiden0z/pptx-renderer': {
      RECOMMENDED_ZIP_LIMITS: { maxEntries: 10000 },
      PptxViewer: class {
        constructor(container, options) { this.container = container; this.options = options; this.destroyed = 0; }
        open(bytes, { signal }) {
          return new Promise((resolve, reject) => opened.push({ viewer: this, bytes, signal, resolve, reject }));
        }
        destroy() { this.destroyed++; }
      },
    },
  });
  const doc = {
    documentElement: {},
    body: { replaceChildren() {} },
    createElement() {
      const element = { removed: false, remove() { this.removed = true; } };
      containers.push(element);
      return element;
    },
    querySelectorAll: () => [],
  };
  let props = { blob: new Blob(['first']), kind: 'pptx', name: 'slides.pptx', visible: true };
  const render = () => h.render(h.OfficePreview, props);
  const frame = find(render(), (el) => el.type === 'iframe');
  assert.equal(frame.props.sandbox, 'allow-same-origin allow-scripts');
  assert.ok(frame.props.srcDoc.includes("default-src 'none'"));
  assert.ok(frame.props.srcDoc.includes("script-src 'none'"));
  frame.props.onLoad({ currentTarget: { contentDocument: doc } });
  render(); await settled();
  assert.equal(opened[0].viewer.options.externalMedia, 'block');
  props = { ...props, blob: new Blob(['second']) };
  render(); await settled();
  assert.equal(opened[0].signal.aborted, true);
  assert.equal(opened[0].viewer.destroyed, 1);
  assert.equal(containers[0].removed, true);
  opened[1].reject(new Error('invalid archive')); await settled();
  assert.ok(find(render(), (el) => el.props.role === 'status').props.children.includes('无法预览'));
  opened[0].resolve(); await settled();
  assert.ok(find(render(), (el) => el.props.role === 'status').props.children.includes('无法预览'));
  props = { ...props, blob: new Blob(['third']) };
  render(); await settled();
  opened[2].resolve(); await settled();
  assert.equal(find(render(), (el) => el.props.role === 'status'), null);
  h.dispose();
  assert.equal(opened[2].signal.aborted, true);
  assert.equal(opened[2].viewer.destroyed, 1);
  assert.equal(containers[2].removed, true);
});

test('音视频提供播放控件、不自动播放，隐藏暂停，解码失败明确显示', async () => {
  for (const name of ['audio.wav', 'video.mp4']) {
    const h = harness({ preview: async () => ({ blob: new Blob(['media']), etag: 'v1' }) });
    const viewer = h.FileViewer.type({ name, path: `/repo/${name}`, visible: true });
    const render = (visible = true) => h.render(viewer.type, { ...viewer.props, visible });
    render(); await settled(); render();
    const media = find(render(), (el) => el.type === 'audio' || el.type === 'video');
    assert.equal(media.props.controls, true);
    assert.equal(media.props.autoPlay, undefined);
    let pauses = 0;
    media.props.ref({ pause() { pauses++; } });
    h.visibility(true);
    assert.equal(pauses, 1);
    h.visibility(false);
    render(false);
    assert.equal(pauses, 2);
    media.props.onError();
    assert.ok(find(render(false), (el) => el.props.text?.includes('无法播放')));
    h.dispose();
  }
});
