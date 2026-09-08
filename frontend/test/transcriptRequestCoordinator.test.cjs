const assert = require('node:assert/strict');
const fs = require('node:fs');
const ts = require('typescript');

require.extensions['.ts'] = function loadTs(module, filename) {
  const source = fs.readFileSync(filename, 'utf8');
  const output = ts.transpileModule(source, {
    compilerOptions: {
      module: ts.ModuleKind.CommonJS,
      target: ts.ScriptTarget.ES2022,
      esModuleInterop: true,
    },
  }).outputText;
  module._compile(output, filename);
};

const {
  createTranscriptRequestCoordinator,
} = require('../src/services/transcriptRequestCoordinator.ts');
const { ChatTreeApiError } = require('../src/api/errors.ts');

const retryTimers = new Map();
const retryDelays = [];
const retryWindow = {
  setTimeout(callback, delay) {
    retryDelays.push(delay);
    retryTimers.set(callback, callback);
    return callback;
  },
  clearTimeout(handle) { retryTimers.delete(handle); },
};

async function runNextRetry() {
  const callback = retryTimers.keys().next().value;
  assert.ok(callback, '可重试失败必须保留一个等待中的请求');
  retryTimers.delete(callback);
  callback();
  await new Promise(setImmediate);
}

function deferred() {
  let resolve;
  let reject;
  const promise = new Promise((resolvePromise, rejectPromise) => {
    resolve = resolvePromise;
    reject = rejectPromise;
  });
  return { promise, resolve, reject };
}

function snapshot(conversationId, tipNodeId, revision = 1) {
  return {
    conversation_id: conversationId,
    node_id: tipNodeId,
    revision,
    items: [],
  };
}

function harness(fetchSnapshot) {
  let visible = { conversationId: 'conv-1', tipNodeId: 'node-1' };
  const loading = [];
  const snapshots = [];
  const errors = [];
  const coordinator = createTranscriptRequestCoordinator({
    fetchSnapshot,
    getVisibleTarget: () => visible,
    onLoadingChange: (value) => loading.push(value),
    onSnapshot: (value) => snapshots.push(value),
    onErrorChange: (value) => errors.push(value),
  });
  return {
    coordinator,
    loading,
    snapshots,
    errors,
    setVisible(value) {
      visible = value;
    },
  };
}

async function testSameVisibleTargetCoalescesOneRequest() {
  const pending = deferred();
  const calls = [];
  const state = harness(async (...args) => {
    calls.push(args);
    return pending.promise;
  });
  const target = { conversationId: 'conv-1', tipNodeId: 'node-1' };

  const first = state.coordinator.request(target);
  const second = state.coordinator.request(target);
  assert.equal(first, second);
  await Promise.resolve();
  assert.equal(calls.length, 1);
  assert.equal(calls[0][2] instanceof AbortSignal, true);

  pending.resolve(snapshot('conv-1', 'node-1'));
  await first;
  assert.equal(state.snapshots.length, 1);
  assert.equal(state.errors.at(-1), null);
  assert.equal(state.loading.at(-1), false);
}

async function testNewTargetAbortsOldAndOnlyLatestCanCommit() {
  const firstPending = deferred();
  const secondPending = deferred();
  const signals = [];
  const state = harness(async (_conversationId, tipNodeId, signal) => {
    signals.push(signal);
    return tipNodeId === 'node-1' ? firstPending.promise : secondPending.promise;
  });

  const first = state.coordinator.request({
    conversationId: 'conv-1',
    tipNodeId: 'node-1',
  });
  await Promise.resolve();
  state.setVisible({ conversationId: 'conv-1', tipNodeId: 'node-2' });
  const second = state.coordinator.request({
    conversationId: 'conv-1',
    tipNodeId: 'node-2',
  });
  await Promise.resolve();
  assert.equal(signals[0].aborted, true);
  assert.equal(signals[1].aborted, false);

  firstPending.resolve(snapshot('conv-1', 'node-1'));
  secondPending.resolve(snapshot('conv-1', 'node-2', 2));
  await Promise.all([first, second]);

  assert.deepEqual(
    state.snapshots.map((item) => item.node_id),
    ['node-2'],
  );
}

async function testMismatchedSnapshotAndHiddenTargetCannotCommit() {
  const state = harness(async () => snapshot('conv-1', 'wrong-node'));
  await state.coordinator.request({
    conversationId: 'conv-1',
    tipNodeId: 'node-1',
  });
  assert.deepEqual(state.snapshots, []);

  const pending = deferred();
  const hidden = harness(async () => pending.promise);
  const request = hidden.coordinator.request({
    conversationId: 'conv-1',
    tipNodeId: 'node-1',
  });
  hidden.setVisible({ conversationId: 'conv-2', tipNodeId: 'node-2' });
  pending.resolve(snapshot('conv-1', 'node-1'));
  await request;
  assert.deepEqual(hidden.snapshots, []);
}

async function testErrorIsVisibleButCancellationIsSilent() {
  const boom = new Error('transcript failed');
  const failed = harness(async () => {
    throw boom;
  });
  await failed.coordinator.request({
    conversationId: 'conv-1',
    tipNodeId: 'node-1',
  });
  assert.equal(failed.errors.at(-1), boom);

  const pending = deferred();
  const cancelled = harness(async () => pending.promise);
  const request = cancelled.coordinator.request({
    conversationId: 'conv-1',
    tipNodeId: 'node-1',
  });
  await Promise.resolve();
  cancelled.coordinator.cancelActive();
  pending.reject(Object.assign(new Error('aborted'), { name: 'AbortError' }));
  await request;
  assert.deepEqual(cancelled.errors, [null]);
  assert.deepEqual(cancelled.snapshots, []);
}

async function testRetryableFailureRetainsRequestUntilTerminalSnapshotArrives() {
  let attempts = 0;
  const error = new ChatTreeApiError('无法连接到服务器', { code: 'network_error', retryable: true });
  const terminal = { ...snapshot('conv-1', 'node-1', 9), items: [
    { id: 'answer', type: 'assistant_answer', content: '前半段。后半段。', status: 'complete' },
  ] };
  const state = harness(async () => {
    if (++attempts <= 5) throw error;
    return terminal;
  });
  const target = { conversationId: 'conv-1', tipNodeId: 'node-1' };
  const request = state.coordinator.request(target);
  let settled = false;
  void request.then(() => { settled = true; });
  await new Promise(setImmediate);
  assert.equal(state.errors.at(-1), error, '保留已有内容并显示连接失败');
  assert.equal(settled, false, '失败不代表终态校准已经完成');
  assert.equal(state.coordinator.request(target), request, '等待重试时同目标仍合并请求');
  assert.deepEqual(state.snapshots, []);
  const firstDelay = retryDelays.length - 1;
  for (let index = 0; index < 5; index += 1) await runNextRetry();
  await request;
  assert.deepEqual(retryDelays.slice(firstDelay), [1000, 2000, 5000, 10000, 10000]);
  assert.deepEqual(state.snapshots, [terminal]);
  assert.equal(state.errors.at(-1), null);
  assert.equal(state.loading.at(-1), false);
  assert.equal(retryTimers.size, 0, '成功后不再重试');
}

async function testRetryStopsWhenCancelledOrTargetChanges() {
  for (const mode of ['cancel', 'switch', 'hidden']) {
    let oldAttempts = 0;
    const state = harness(async (_conversationId, tipNodeId) => {
      if (tipNodeId === 'node-2') return snapshot('conv-1', 'node-2');
      oldAttempts += 1;
      throw new ChatTreeApiError('请求超时', { code: 'request_timeout', retryable: true });
    });
    const request = state.coordinator.request({ conversationId: 'conv-1', tipNodeId: 'node-1' });
    await new Promise(setImmediate);
    assert.equal(retryTimers.size, 1);
    if (mode === 'cancel') {
      state.coordinator.cancelActive();
    } else {
      state.setVisible({ conversationId: 'conv-1', tipNodeId: 'node-2' });
      if (mode === 'switch') {
        await state.coordinator.request({ conversationId: 'conv-1', tipNodeId: 'node-2' });
      } else {
        await runNextRetry();
      }
    }
    await request;
    assert.equal(oldAttempts, 1, '旧目标不能在取消或切换后继续请求');
    assert.equal(retryTimers.size, 0);
    assert.deepEqual(state.snapshots.map(item => item.node_id), mode === 'switch' ? ['node-2'] : []);
  }
}

async function testNonRetryableResponseDoesNotLoop() {
  let attempts = 0;
  const error = new ChatTreeApiError('无效响应', { code: 'unexpected_response', retryable: false });
  const state = harness(async () => { attempts += 1; throw error; });
  await state.coordinator.request({ conversationId: 'conv-1', tipNodeId: 'node-1' });
  assert.equal(attempts, 1);
  assert.equal(retryTimers.size, 0);
  assert.equal(state.errors.at(-1), error);
}

(async () => {
  const originalWindow = globalThis.window;
  globalThis.window = retryWindow;
  try {
    await testSameVisibleTargetCoalescesOneRequest();
    await testNewTargetAbortsOldAndOnlyLatestCanCommit();
    await testMismatchedSnapshotAndHiddenTargetCannotCommit();
    await testErrorIsVisibleButCancellationIsSilent();
    await testRetryableFailureRetainsRequestUntilTerminalSnapshotArrives();
    await testRetryStopsWhenCancelledOrTargetChanges();
    await testNonRetryableResponseDoesNotLoop();
    console.log('transcriptRequestCoordinator tests passed');
  } finally {
    if (originalWindow === undefined) delete globalThis.window;
    else globalThis.window = originalWindow;
  }
})().catch((error) => {
  console.error(error);
  process.exitCode = 1;
});
