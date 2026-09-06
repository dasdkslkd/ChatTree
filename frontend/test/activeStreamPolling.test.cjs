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
      importsNotUsedAsValues: ts.ImportsNotUsedAsValues.Remove,
    },
    fileName: filename,
  }).outputText;
  module._compile(output, filename);
};

const {
  ACTIVE_STREAM_VISIBLE_POLL_MS,
  getActiveStreamPollingDelay,
  shouldStartActiveStreamPolling,
} = require(path.join(__dirname, '../src/utils/streaming.ts'));
const mainPageSource = fs.readFileSync(
  path.join(__dirname, '../src/pages/MainPage.tsx'),
  'utf8',
);

function testUsesFastPollingWhenStreamsAreActive() {
  assert.equal(getActiveStreamPollingDelay({ activeStreamCount: 2, documentHidden: false }), ACTIVE_STREAM_VISIBLE_POLL_MS);
}

function testStopsPollingWhenIdle() {
  assert.equal(getActiveStreamPollingDelay({ activeStreamCount: 0, documentHidden: false }), null);
}

function testPausesPollingWhenDocumentIsHidden() {
  assert.equal(getActiveStreamPollingDelay({ activeStreamCount: 2, documentHidden: true }), null);
}

function testIdleToActiveTransitionStartsPollingImmediately() {
  assert.equal(shouldStartActiveStreamPolling({
    wasActive: false,
    isActive: true,
    documentHidden: false,
  }), true);
  assert.equal(shouldStartActiveStreamPolling({
    wasActive: true,
    isActive: true,
    documentHidden: false,
  }), false);
  assert.equal(shouldStartActiveStreamPolling({
    wasActive: false,
    isActive: true,
    documentHidden: true,
  }), false);
}

function testTerminalRunImmediatelyRefreshesSidebarCount() {
  assert.match(
    mainPageSource,
    /const unsubscribeFinish = streamManager\.onFinish\(\(\) => \{\s*void syncBackendActiveStreams\(\);\s*\}\);/,
  );
  assert.match(
    mainPageSource,
    /if \(syncing\) \{\s*resyncRequested = true;\s*return;\s*\}/,
  );
  assert.match(
    mainPageSource,
    /if \(resyncRequested && !cancelled\) \{\s*resyncRequested = false;\s*void syncBackendActiveStreams\(\);\s*\}/,
  );
}

function main() {
  testUsesFastPollingWhenStreamsAreActive();
  testStopsPollingWhenIdle();
  testPausesPollingWhenDocumentIsHidden();
  testIdleToActiveTransitionStartsPollingImmediately();
  testTerminalRunImmediatelyRefreshesSidebarCount();
  console.log('activeStreamPolling tests passed');
}

main();
