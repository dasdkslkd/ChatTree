const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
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

const clientPath = path.join(__dirname, '../src/api/client.ts');
const leaseFetchPath = path.join(__dirname, '../src/api/leaseFetch.ts');
const perfMarksPath = path.join(__dirname, '../src/perf/marks.ts');

let nextResponse;
let lastSseUrl;

require.cache[require.resolve(clientPath)] = {
  id: clientPath,
  filename: clientPath,
  loaded: true,
  exports: {
    apiClient: {
      async get() { throw new Error('unexpected apiClient.get'); },
      async post() { throw new Error('unexpected apiClient.post'); },
    },
  },
};

require.cache[require.resolve(leaseFetchPath)] = {
  id: leaseFetchPath,
  filename: leaseFetchPath,
  loaded: true,
  exports: {
    async leaseGuardedFetch(url) {
      lastSseUrl = url;
      if (!nextResponse) throw new Error('missing SSE response');
      const response = nextResponse;
      nextResponse = undefined;
      return response;
    },
  },
};

require.cache[require.resolve(perfMarksPath)] = {
  id: perfMarksPath,
  filename: perfMarksPath,
  loaded: true,
  exports: {
    perfNow: () => 0,
    recordMark() {},
    recordSpan() {},
  },
};

const { ChatTreeApiError } = require('../src/api/errors.ts');
const { runsApi } = require('../src/api/runs.ts');

const encoder = new TextEncoder();

const patchEvent = 'data: {"type":"transcript_patch","conversation_id":"conv-1","node_id":"node-1","revision":1,"operations":[]}\n\n';
const patchPayload = {
  type: 'transcript_patch',
  conversation_id: 'conv-1',
  node_id: 'node-1',
  revision: 1,
  operations: [],
};
const discoveryPayload = {
  type: 'run_discovered',
  source_run_id: 'run-parent',
  event_index: 2,
  run: {
    run_id: 'run-child',
    conversation_id: 'conv-1',
    kind: 'subagent',
    status: 'running',
    event_count: 0,
    created_at: 1,
    updated_at: 1,
  },
};

function sseResponse(chunks, failure) {
  let index = 0;
  const body = new ReadableStream({
    pull(controller) {
      if (index < chunks.length) {
        controller.enqueue(encoder.encode(chunks[index]));
        index += 1;
        return;
      }
      if (failure) {
        controller.error(failure);
        return;
      }
      controller.close();
    },
  });
  return new Response(body, {
    status: 200,
    headers: { 'Content-Type': 'text/event-stream' },
  });
}

async function collect(stream) {
  const events = [];
  for await (const event of stream) events.push(event);
  return events;
}

function isUnexpectedResponse(error) {
  return error instanceof ChatTreeApiError
    && error.code === 'unexpected_response'
    && error.retryable === false;
}

function isNetworkError(error) {
  return error instanceof ChatTreeApiError
    && error.code === 'network_error'
    && error.retryable === true;
}

async function testRunsOrderlyEofWithoutDoneFailsClosed() {
  nextResponse = sseResponse([patchEvent]);
  await assert.rejects(
    collect(runsApi.attach('run-1', {})),
    isUnexpectedResponse,
  );
}

async function testRunsAcceptsFinalDoneWithoutTrailingDelimiter() {
  nextResponse = sseResponse([
    `: keepalive\n\n${patchEvent}: keepalive\n\ndata:[DONE]`,
  ]);
  const events = await collect(runsApi.attach('run-2', {}));
  assert.deepEqual(events, [patchPayload]);
}

async function testRunsMidReadFailureRemainsNetworkError() {
  nextResponse = sseResponse(
    [patchEvent],
    new TypeError('network dropped'),
  );
  await assert.rejects(
    collect(runsApi.attach('run-3', {})),
    isNetworkError,
  );
}

async function testRunsAcceptsControlAndTranscriptEvents() {
  nextResponse = sseResponse([
    `data: ${JSON.stringify(discoveryPayload)}\n\n${patchEvent}data: [DONE]\n\n`,
  ]);
  const events = await collect(runsApi.attach('run-parent', {}));
  assert.deepEqual(events, [discoveryPayload, patchPayload]);
}

async function testRunTranscriptUsesRevisionedIsolatedEndpoint() {
  const runPatch = {
    ...patchPayload,
    node_id: null,
    revision: 8,
  };
  nextResponse = sseResponse([
    `data: ${JSON.stringify(runPatch)}\n\ndata: [DONE]\n\n`,
  ]);

  const events = await collect(runsApi.streamTranscript('run-child', 7, {}));

  assert.deepEqual(events, [runPatch]);
  assert.equal(lastSseUrl, '/runs/run-child/transcript/events?from_revision=7');
}

async function testRunTranscriptRejectsControlEvents() {
  nextResponse = sseResponse([
    `data: ${JSON.stringify(discoveryPayload)}\n\ndata: [DONE]\n\n`,
  ]);
  await assert.rejects(
    collect(runsApi.streamTranscript('run-child', 0, {})),
    isUnexpectedResponse,
  );
}

(async () => {
  await testRunsOrderlyEofWithoutDoneFailsClosed();
  await testRunsAcceptsFinalDoneWithoutTrailingDelimiter();
  await testRunsMidReadFailureRemainsNetworkError();
  await testRunsAcceptsControlAndTranscriptEvents();
  await testRunTranscriptUsesRevisionedIsolatedEndpoint();
  await testRunTranscriptRejectsControlEvents();
  console.log('SSE EOF contract tests passed');
})().catch((error) => {
  console.error(error);
  process.exitCode = 1;
});
