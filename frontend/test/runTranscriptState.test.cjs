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

const snapshots = [
  {
    scope: 'run',
    run_id: 'child-1',
    status: 'running',
    conversation_id: 'conv-1',
    node_id: null,
    revision: 0,
    run_revisions: { 'child-1': 0 },
    items: [],
  },
  {
    scope: 'run',
    run_id: 'child-1',
    status: 'completed',
    conversation_id: 'conv-1',
    node_id: null,
    revision: 1,
    run_revisions: { 'child-1': null },
    items: [{
      id: 'answer-1',
      type: 'assistant_answer',
      conversation_id: 'conv-1',
      node_id: 'node-1',
      message_id: 'message-1',
      content: 'done',
      status: 'complete',
    }],
  },
];
const terminalRun = {
  run_id: 'child-1',
  conversation_id: 'conv-1',
  kind: 'subagent',
  status: 'completed',
  event_count: 1,
  created_at: 1,
  updated_at: 2,
};
const views = [];
const trackedRuns = [];
let cleanup;

const react = {
  useState(initial) {
    let value = initial;
    return [value, (next) => {
      value = typeof next === 'function' ? next(value) : next;
      views.push(value);
    }];
  },
  useEffect(effect) {
    cleanup = effect();
  },
};
const runsApi = {
  async getTranscript() {
    const snapshot = snapshots.shift();
    if (!snapshot) throw new Error('unexpected transcript snapshot request');
    return snapshot;
  },
  async *streamTranscript() {
    yield {
      type: 'transcript_patch',
      conversation_id: 'conv-1',
      node_id: null,
      run_id: 'child-1',
      revision: 1,
      base_revision: 0,
      reset: false,
      terminal: false,
      operations: [],
    };
  },
  async get() {
    return terminalRun;
  },
};

const originalLoad = Module._load;
Module._load = function loadStub(request, parent, isMain) {
  if (request === 'react') return react;
  if (request === '../api/runs') return { runsApi };
  if (request === '../services/streamManager') {
    return { streamManager: { trackRun: (run) => trackedRuns.push(run) } };
  }
  return originalLoad.call(this, request, parent, isMain);
};

async function waitFor(predicate) {
  for (let attempt = 0; attempt < 20; attempt += 1) {
    if (predicate()) return;
    await new Promise((resolve) => setImmediate(resolve));
  }
  throw new Error('run transcript state machine did not settle');
}

(async () => {
  try {
    const { useRunTranscript } = require(path.join(__dirname, '../src/hooks/useRunTranscript.ts'));
    useRunTranscript('child-1');
    await waitFor(() => trackedRuns.length === 1);

    assert.equal(snapshots.length, 0, 'normal SSE completion must reload the terminal snapshot');
    assert.deepEqual(trackedRuns, [terminalRun]);
    assert.equal(views.at(-1).state.revision, 1);
    assert.equal(views.at(-1).state.items[0].content, 'done');
    console.log('run transcript terminal state tests passed');
  } finally {
    cleanup?.();
    Module._load = originalLoad;
  }
})().catch((error) => {
  console.error(error);
  process.exitCode = 1;
});
