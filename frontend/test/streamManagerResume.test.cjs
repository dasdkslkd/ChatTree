const assert = require('node:assert/strict');
const fs = require('node:fs');
const Module = require('node:module');
const path = require('node:path');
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

class RetryableApiError extends Error {
  constructor(message) {
    super(message);
    this.retryable = true;
  }
}

const calls = { start: 0, attach: [], status: [], stop: [] };
let scenario = 'reconnect';
let signalStopStreamReady;
let releaseStopStream;
const messageApi = {
  async startRun() {
    calls.start += 1;
    return {
      run_id: 'run-1',
      created: true,
      status: 'running',
      kind: 'chat',
      anchor_node_id: null,
      target_node_id: null,
    };
  },
};
const runsApi = {
  async get(runId) {
    calls.status.push(runId);
    return { run_id: runId, status: 'running' };
  },
  async *attach(runId, options = {}) {
    calls.attach.push(runId);
    if (scenario === 'stop-drain') {
      signalStopStreamReady?.();
      await new Promise((resolve) => { releaseStopStream = resolve; });
      if (options.signal?.aborted) {
        const error = new Error('aborted');
        error.name = 'AbortError';
        throw error;
      }
      yield {
        type: 'transcript_patch',
        conversation_id: 'conv-1',
        node_id: 'node-1',
        revision: 1,
        operations: [{
          op: 'upsert',
          index: 0,
          item: { type: 'run_status', run_id: runId, status: 'stopped' },
        }],
      };
      return;
    }
    if (calls.attach.length === 1) throw new RetryableApiError('stream dropped');
    yield {
      type: 'transcript_patch',
      conversation_id: 'conv-1',
      node_id: 'node-1',
      revision: 1,
      operations: [{
        op: 'upsert',
        index: 0,
        item: { type: 'run_status', run_id: runId, status: 'completed' },
      }],
    };
  },
  async stop(runId) {
    calls.stop.push(runId);
    releaseStopStream?.();
  },
};

const originalLoad = Module._load;
const originalWindow = globalThis.window;
Module._load = function loadStub(request, parent, isMain) {
  if (request === '../api/message') return { messageApi };
  if (request === '../api/runs') return { runsApi };
  if (request === '../api/errors') return { ChatTreeApiError: RetryableApiError };
  if (request === './slashRegistry') return { slashRegistry: { match: () => null } };
  if (request === '../perf/client') return { flushPerfEvents: async () => {} };
  if (request === '../perf/marks') {
    return { perfNow: () => 0, recordMark() {}, recordSpan() {} };
  }
  return originalLoad.call(this, request, parent, isMain);
};

globalThis.window = {
  setInterval: () => 1,
  clearInterval() {},
  setTimeout(callback) {
    queueMicrotask(callback);
    return 1;
  },
  clearTimeout() {},
};

async function main() {
  try {
    const { StreamManager } = require(path.join(__dirname, '../src/services/streamManager.ts'));
    const manager = new StreamManager();

    await manager.startStream('conv-1', { content: 'hello' }, 'hello');

    assert.equal(calls.start, 1, 'transport reconnect must not resubmit the user message');
    assert.deepEqual(calls.attach, ['run-1', 'run-1']);
    assert.deepEqual(calls.status, ['run-1']);
    assert.equal(manager.getConversationStates('conv-1')[0].status, 'completed');

    scenario = 'stop-drain';
    calls.attach.length = 0;
    const stopManager = new StreamManager();
    const streamReady = new Promise((resolve) => { signalStopStreamReady = resolve; });
    const finished = new Promise((resolve) => { stopManager.onFinish(resolve); });
    const streaming = stopManager.startStream('conv-1', { content: 'stop me' }, 'stop me');
    await streamReady;
    await stopManager.stopRun('run-1');
    await streaming;
    const finishInfo = await finished;

    assert.deepEqual(calls.stop, ['run-1']);
    assert.equal(stopManager.getConversationStates('conv-1')[0].status, 'stopped');
    assert.deepEqual(
      { status: finishInfo.status, drained: finishInfo.drained },
      { status: 'stopped', drained: true },
    );
    console.log('streamManager resume tests passed');
  } finally {
    Module._load = originalLoad;
    if (originalWindow === undefined) delete globalThis.window;
    else globalThis.window = originalWindow;
  }
}

main().catch((error) => {
  console.error(error);
  process.exitCode = 1;
});
