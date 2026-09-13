const assert = require('node:assert/strict');
const fs = require('node:fs');
const Module = require('node:module');
const ts = require('typescript');

require.extensions['.ts'] = function loadTs(module, filename) {
  const source = fs.readFileSync(filename, 'utf8');
  const output = ts.transpileModule(source, {
    compilerOptions: {
      module: ts.ModuleKind.CommonJS,
      target: ts.ScriptTarget.ES2022,
      esModuleInterop: true,
      importsNotUsedAsValues: ts.ImportsNotUsedAsValues.Remove,
    },
    fileName: filename,
  }).outputText;
  module._compile(output, filename);
};

require.extensions['.tsx'] = function loadTsx(module, filename) {
  const source = fs.readFileSync(filename, 'utf8');
  const output = ts.transpileModule(source, {
    compilerOptions: {
      module: ts.ModuleKind.CommonJS,
      target: ts.ScriptTarget.ES2022,
      esModuleInterop: true,
      jsx: ts.JsxEmit.ReactJSX,
    },
    fileName: filename,
  }).outputText;
  module._compile(output, filename);
};

function createHookRuntime() {
  let cursor = 0;
  const slots = [];
  const effects = [];
  let pendingEffects = [];

  const depsEqual = (left, right) => (
    left !== undefined
    && right !== undefined
    && left.length === right.length
    && left.every((value, index) => Object.is(value, right[index]))
  );

  return {
    react: {
      lazy() { return function LazyComponent() { return null; }; },
      Suspense({ children }) { return children; },
      useEffect(setup, deps) {
        const index = cursor++;
        const previous = effects[index];
        if (!previous || !depsEqual(previous.deps, deps)) {
          pendingEffects.push({ index, setup, deps });
        }
      },
      useMemo(factory, deps) {
        const index = cursor++;
        const previous = slots[index];
        if (!previous || !depsEqual(previous.deps, deps)) {
          slots[index] = { deps, value: factory() };
        }
        return slots[index].value;
      },
      useRef(initialValue) {
        const index = cursor++;
        if (!slots[index]) slots[index] = { current: initialValue };
        return slots[index];
      },
      useState(initialValue) {
        const index = cursor++;
        if (!slots[index]) slots[index] = { value: initialValue };
        return [slots[index].value, value => { slots[index].value = value; }];
      },
    },
    beginRender() {
      cursor = 0;
      pendingEffects = [];
    },
    flushEffects() {
      for (const pending of pendingEffects) {
        effects[pending.index]?.cleanup?.();
        const cleanup = pending.setup();
        effects[pending.index] = { deps: pending.deps, cleanup };
      }
      pendingEffects = [];
    },
    unmount() {
      for (const effect of effects) effect?.cleanup?.();
      effects.length = 0;
    },
  };
}

function containsLazyBusinessTree(value) {
  if (!value || typeof value !== 'object') return false;
  if (typeof value.type === 'function' && value.type.name === 'LazyComponent') return true;
  return Object.values(value).some(containsLazyBusinessTree);
}

function findContextUsageText(value) {
  if (!value || typeof value !== 'object') return null;
  const props = value.props || {};
  const children = Array.isArray(props.children) ? props.children : [props.children];
  if (
    value.type === 'span'
    && props.style
    && props.style.fontVariantNumeric === 'tabular-nums'
    && children.some((child) => typeof child === 'string' && child.includes(' / '))
  ) {
    return children.filter((child) => typeof child === 'string').join('');
  }
  for (const child of children) {
    const found = findContextUsageText(child);
    if (found) return found;
  }
  return null;
}

const hookRuntime = createHookRuntime();
const ownerInstances = [];
let conversationStoreState = { messages: [] };
let runStates = [];
class FakeInitializationOwner {
  constructor(options) {
    this.options = options;
    this.started = 0;
    this.connected = [];
    this.disposed = 0;
    ownerInstances.push(this);
  }
  start() { this.started += 1; }
  setConnected(value) { this.connected.push(value); }
  dispose() { this.disposed += 1; }
}

let perfLoads = 0;
const lifecycleRegistrations = [];
let lifecycleDisposals = 0;
const originalLoad = Module._load;
const originalWindow = globalThis.window;
const originalDocument = globalThis.document;

const genericComponent = () => null;
const modelStoreState = {
  config: {},
  error: null,
  async loadConfig() {},
};
function useModelStore() {
  return {
    currentProvider: null,
    currentModel: null,
    loadMetadata() {},
    config: { context_window: 10000 },
    getMetadata() { return undefined; },
  };
}
useModelStore.getState = () => modelStoreState;

Module._load = function loadStub(request, parent, isMain) {
  if (request === 'react') return hookRuntime.react;
  if (request === 'react/jsx-runtime') {
    return {
      Fragment: Symbol('Fragment'),
      jsx: (type, props, key) => ({ type, props, key }),
      jsxs: (type, props, key) => ({ type, props, key }),
    };
  }
  if (request === './serverSessionInitialization') {
    return {
      ServerSessionInitializationOwner: FakeInitializationOwner,
      initializeServerSessionStores: async () => {},
    };
  }
  if (request === './pageLifecycle') {
    return {
      installPageLifecycleFlush(pageTarget, visibilityTarget, flush) {
        lifecycleRegistrations.push({ pageTarget, visibilityTarget, flush });
        return () => { lifecycleDisposals += 1; };
      },
    };
  }
  if (request === '../perf/client') {
    return {
      flushPerfEventsSync() {},
      loadPerfConfig() { perfLoads += 1; return Promise.resolve({}); },
    };
  }
  if (request === '../store/navigationStore') {
    return { useNavigationStore: () => ({ activePage: 'chat', settingsSection: 'providers', openSettings() {} }) };
  }
  if (request === '../store/modelStore') return { useModelStore };
  if (request === '../store/conversationStore') return { useConversationStore: () => conversationStoreState };
  if (request === '../hooks/useRunManager') return { useRunManager: id => runStates.filter(run => run.conversationId === id) };
  if (request === '../components/SettingsDialog') return { SettingsPageView: genericComponent };
  if (request === 'lucide-react') return { Gauge: genericComponent, Share2: genericComponent, Wifi: genericComponent, WifiOff: genericComponent, Loader2: genericComponent, AlertCircle: genericComponent, History: genericComponent };
  if (request.startsWith('@/components/')) {
    return new Proxy({}, { get: () => genericComponent });
  }
  if (request.endsWith('.css')) return {};
  return originalLoad.call(this, request, parent, isMain);
};

async function main() {
  try {
    const source = fs.readFileSync(
      require.resolve('../src/runtime/ServerSessionApp.tsx'),
      'utf8',
    );
    assert.doesNotMatch(
      source,
      /\{connected && \(/,
      'a recoverable disconnect must not gate the installed business subtree',
    );
    assert.match(
      source,
      /退回树当前节点的用量/,
      'context usage must fall back to the tree current node when the tip node is missing from treeData',
    );
    assert.match(
      source,
      /treeData\.nodes\.find\(\(n\) => n\.id === treeData\.current_node_id\)/,
      'the fallback resolves the tree current node from treeData',
    );
    globalThis.window = { name: 'page-target' };
    globalThis.document = { name: 'visibility-target' };
    const { default: ServerSessionApp } = require('../src/runtime/ServerSessionApp.tsx');
    const binding = Object.freeze({
      profileId: 'profile-a',
      apiBase: '/p/profile-a/api/v1',
      serverInstanceId: '11111111-1111-4111-8111-111111111111',
      connectionEpoch: 1,
      connectionLeaseId: '22222222-2222-4222-8222-222222222222',
    });

    const businessTreePresent = [];
    for (const connected of [true, false, true]) {
      hookRuntime.beginRender();
      const rendered = ServerSessionApp({ binding, connected });
      businessTreePresent.push(containsLazyBusinessTree(rendered));
      hookRuntime.flushEffects();
    }

    assert.equal(ownerInstances.length, 1, 'one owner is constructed for the mounted realm');
    assert.equal(ownerInstances[0].started, 1);
    assert.deepEqual(ownerInstances[0].connected, [true, false, true]);
    assert.deepEqual(
      businessTreePresent,
      [true, true, true],
      'the bound business subtree remains installed through a recoverable disconnect',
    );
    assert.equal(perfLoads, 1);
    assert.equal(lifecycleRegistrations.length, 1);
    assert.equal(lifecycleRegistrations[0].pageTarget, globalThis.window);
    assert.equal(lifecycleRegistrations[0].visibilityTarget, globalThis.document);

    // 发送新消息瞬时状态：当前节点切到新节点 B（尚未进入 treeData），
    // 上下文用量应回退到树当前节点 A 的用量，而不是归零。
    conversationStoreState = {
      currentConversation: { id: 'conv-1', current_node_id: 'A' },
      treeData: {
        root_node_id: 'root',
        current_node_id: 'A',
        nodes: [
          { id: 'root', parent_id: null, children_ids: ['A'], user_content: '', assistant_content: '', model_id: null, task_context_mode: 'attached', timestamp: 0, is_current: false, is_root: true },
          { id: 'A', parent_id: 'root', children_ids: [], user_content: 'hi', assistant_content: 'ok', model_id: null, task_context_mode: 'attached', timestamp: 0, is_current: true, is_root: false, usage: { active_context_usage: { total_tokens: 100 } } },
        ],
      },
      currentNodeId: 'B',
      loadTree: async () => {},
    };
    hookRuntime.beginRender();
    const fallbackRendered = ServerSessionApp({ binding, connected: true });
    const fallbackText = findContextUsageText(fallbackRendered);
    assert.ok(fallbackText, 'context usage text should render when the tip node is not in treeData');
    assert.match(fallbackText, /^100/, 'context usage falls back to the tree current node usage instead of 0');

    const render = () => {
      hookRuntime.beginRender();
      const result = ServerSessionApp({ binding, connected: true });
      hookRuntime.flushEffects();
      return result;
    };
    const rateText = rendered => JSON.stringify(rendered).match(/"([^"\n]* · 平均 [^"\n]*)"/)?.[1] ?? null;
    const select = (id, tree) => {
      conversationStoreState = {
        currentConversation: { id, current_node_id: 'node' }, currentNodeId: 'node',
        treeData: tree, loadTree: async () => {},
      };
    };
    const history = { current_node_id: 'node', nodes: [{
      id: 'node', usage: { active_context_usage: { input_tokens: 2000, output_tokens: 1000, total_tokens: 3000 } },
    }] };
    select('history', null);
    assert.equal(rateText(render()), null);
    select('history', history);
    assert.equal(rateText(render()), null, '加载历史用量不能产生生成速度');

    const generationRate = { instant: 30, low: 20, peak: 40, avg: 25 };
    runStates = [{
      runId: 'run-live', conversationId: 'live', kind: 'chat', status: 'streaming',
      nodeId: 'node', targetNodeId: 'node', createdAt: 1,
      usage: { input_tokens: 1000, output_tokens: 100, total_tokens: 1100, cached_tokens: 800, reasoning_tokens: 40 },
      generationRate,
    }];
    select('live', history);
    assert.equal(rateText(render()), '30 · 平均 25');
    assert.match(findContextUsageText(render()), /^1.1K/, '运行用量优先于旧树数据');
    select('other', history);
    assert.equal(rateText(render()), null, '其他会话不能继承速度');
    select('live', history);
    assert.equal(rateText(render()), '30 · 平均 25', '切回运行时读取原有采样结果');
    runStates = [{ ...runStates[0], usage: { input_tokens: 5000, output_tokens: 3000, total_tokens: 8000 } }];
    assert.equal(rateText(render()), '30 · 平均 25', '接口校正用量不会改变采样速度');
    runStates = [{ ...runStates[0], runId: 'run-next', generationRate: null, usage: { total_tokens: 0 } }];
    assert.equal(rateText(render()), null, '新运行不能沿用旧速度');
    assert.match(findContextUsageText(render()), /^0/, '明确的零用量不能回退到其他节点');

    select('live', { current_node_id: 'node', nodes: [{
      id: 'node', usage: { active_context_usage: { input_tokens: 10, output_tokens: 5, total_tokens: 15 } },
    }] });
    for (const status of ['completed', 'error', 'stopped']) {
      runStates = [{ ...runStates[0], status, usage: { total_tokens: 9116 } }];
      assert.match(findContextUsageText(render()), /^15/, '运行结束后必须读取已落盘用量，不能保留流式估算');
    }
    select('live', history);

    // 缓存属于输入、推理属于输出，分段不能重复计算。
    runStates = [];
    history.nodes[0].usage.active_context_usage = {
      input_tokens: 1000, output_tokens: 100, total_tokens: 1100, cached_tokens: 800, reasoning_tokens: 40,
      input_breakdown: { history: 0, user_input: 5, system_prompt: 600, dynamic_prompt: 100, tool_schema: 200 },
    };
    const elements = [];
    const visit = value => {
      if (Array.isArray(value)) { value.forEach(visit); return; }
      if (!value || typeof value !== 'object') return;
      elements.push(value);
      visit(value.props?.children);
    };
    visit(render());
    elements.find(value => value.props?.onMouseEnter && findContextUsageText(value))?.props.onMouseEnter();
    elements.length = 0;
    visit(render());
    const segments = elements.filter(value => ['input', 'output', 'reasoning', 'cache'].includes(value.key) && value.props?.style?.width);
    assert.deepEqual(segments.map(value => [value.key, value.props.style.width]), [
      ['input', '10%'], ['output', '0.6%'], ['reasoning', '0.4%'],
    ]);
    const textContent = value => {
      if (Array.isArray(value)) return value.map(textContent).join('');
      if (value === null || typeof value === 'boolean' || value === undefined) return '';
      if (typeof value !== 'object') return String(value);
      return textContent(value.props?.children);
    };
    assert.deepEqual(
      elements.filter(value => ['history', 'user_input', 'system_prompt', 'dynamic_prompt', 'tool_schema'].includes(value.key)).map(textContent),
      ['历史上下文0', '本轮用户输入5', '系统提示词600', '动态注入100', '工具定义200'],
      '来源估算保留原值，不按供应商输入总量重新分摊；零历史也应明确显示',
    );
    assert.match(textContent(render()), /输入来源（估算）/);
    assert.match(textContent(render()), /缓存命中率80\.0%/);
    select('old', { current_node_id: 'node', nodes: [{ id: 'node', usage: { active_context_usage: { total_tokens: 50 } } }] });
    assert.match(textContent(render()), /来源明细未记录/, '旧记录不虚构来源数据');
    select('live', history);
    assert.match(textContent(render()), /历史上下文0本轮用户输入5/);
    runStates = [{
      runId: 'run-new', conversationId: 'live', kind: 'chat', status: 'streaming',
      nodeId: 'node', targetNodeId: 'node', createdAt: 2,
      usage: { input_tokens: 1500, output_tokens: 10, total_tokens: 1510,
        input_breakdown: { history: 500, user_input: 6, system_prompt: 600, dynamic_prompt: 120, tool_schema: 200 } },
    }];
    assert.match(textContent(render()), /历史上下文500本轮用户输入6/, '实时来源优先于历史快照');

    hookRuntime.unmount();
    assert.equal(ownerInstances[0].disposed, 1);
    assert.equal(lifecycleDisposals, 1);
    console.log('server session app tests passed');
  } finally {
    Module._load = originalLoad;
    if (originalWindow === undefined) delete globalThis.window;
    else globalThis.window = originalWindow;
    if (originalDocument === undefined) delete globalThis.document;
    else globalThis.document = originalDocument;
  }
}

main().catch((error) => {
  console.error(error);
  process.exitCode = 1;
});
