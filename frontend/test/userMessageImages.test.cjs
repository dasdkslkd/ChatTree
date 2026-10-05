const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const ts = require('typescript');

function loadImages(fetchAttachmentBlob) {
  const slots = [];
  let cursor = 0;
  let pending = [];
  const equal = (left, right) => left?.length === right.length
    && right.every((value, index) => Object.is(value, left[index]));
  const hooks = {
    useState(initial) {
      const index = cursor++;
      slots[index] ??= { value: initial };
      return [slots[index].value, (value) => {
        slots[index].value = typeof value === 'function' ? value(slots[index].value) : value;
      }];
    },
    useRef(initial) {
      const index = cursor++;
      slots[index] ??= { current: initial };
      return slots[index];
    },
    useMemo(factory, deps) {
      const index = cursor++;
      if (!equal(slots[index]?.deps, deps)) slots[index] = { deps, value: factory() };
      return slots[index].value;
    },
    useEffect(setup, deps) {
      const index = cursor++;
      if (!equal(slots[index]?.deps, deps)) pending.push(() => {
        slots[index]?.cleanup?.();
        slots[index] = { deps, cleanup: setup() };
      });
    },
  };
  const revoked = [];
  const objectUrls = {
    createObjectURL: URL.createObjectURL,
    revokeObjectURL(url) { revoked.push(url); URL.revokeObjectURL(url); },
  };
  const source = fs.readFileSync(path.join(__dirname, '../src/components/transcript/items/ImageAttachments.tsx'), 'utf8');
  const compiled = ts.transpileModule(source, {
    fileName: 'ImageAttachments.tsx',
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022, jsx: ts.JsxEmit.ReactJSX },
  }).outputText;
  const module = { exports: {} };
  const requireStub = (name) => {
    if (name === 'react') return hooks;
    if (name === 'react/jsx-runtime') return require(name);
    if (name === '../../../api/conversation') return { conversationApi: { fetchAttachmentBlob } };
    if (name === './itemText') return { getItemText: (item) => item.content };
    if (name === '@/lib/utils') return { cn: (...values) => values.filter(Boolean).join(' ') };
    if (name === '../../MarkdownContent') return { default: () => null };
    if (name === 'lucide-react' || name.startsWith('@/components/ui/')) {
      return new Proxy({}, { get: () => () => null });
    }
    throw new Error(`未预期的依赖：${name}`);
  };
  new Function('module', 'exports', 'require', 'URL', compiled)(module, module.exports, requireStub, objectUrls);
  return {
    revoked,
    render(props) {
      cursor = 0;
      pending = [];
      const result = module.exports.ImageAttachments(props);
      for (const effect of pending) effect();
      return result;
    },
    unmount() {
      for (const slot of slots) slot?.cleanup?.();
      slots.length = 0;
    },
  };
}

function images(value) {
  if (Array.isArray(value)) return value.flatMap(images);
  if (!value || typeof value !== 'object') return [];
  return [...(value.type === 'img' ? [value] : []), ...images(value.props?.children)];
}

test('历史图片在状态更新和预览时保留地址，只在附件变化或卸载时释放', async () => {
  const calls = [];
  const view = loadImages(async (...args) => {
    calls.push(args);
    return new Blob(['图片内容'], { type: 'image/png' });
  });
  const props = {
    conversationId: 'conv',
    images: [{ filename: 'first.png', blob: { blob_id: 'first-object' } }],
  };
  try {
    view.render(props);
    await new Promise(setImmediate);
    const first = images(view.render(props))[0];
    assert.equal(calls.length, 1, '图片加载导致的状态更新不应重新下载图片');
    assert.deepEqual(view.revoked, [], '正在展示的图片地址不应被撤销');
    assert.equal(await (await fetch(first.props.src)).text(), '图片内容');

    const tree = view.render(props);
    const buttons = (value) => {
      if (Array.isArray(value)) return value.flatMap(buttons);
      if (!value || typeof value !== 'object') return [];
      return [...(value.type === 'button' ? [value] : []), ...buttons(value.props?.children)];
    };
    buttons(tree)[0].props.onClick();
    const preview = images(view.render({ ...props, expanded: false }));
    assert.equal(preview.length, 2);
    assert.ok(preview.every((image) => image.props.src === first.props.src));
    assert.equal(calls.length, 1, '打开预览和折叠消息不应重新下载图片');
    assert.deepEqual(view.revoked, []);
    view.render({ ...props, images: props.images.map(ref => ({ ...ref })) });
    assert.equal(calls.length, 1, '对象编号相同的回放引用不应重新下载图片');

    const changed = { ...props, images: [{ filename: 'second.png', blob: { blob_id: 'second-object' } }] };
    view.render(changed);
    await new Promise(setImmediate);
    const second = images(view.render(changed))[0];
    assert.deepEqual(calls, [['conv', 'first-object'], ['conv', 'second-object']]);
    assert.deepEqual(view.revoked, [first.props.src]);
    assert.equal((await fetch(second.props.src)).ok, true);
    view.unmount();
    assert.deepEqual(view.revoked, [first.props.src, second.props.src]);
  } finally {
    view.unmount();
  }
});
