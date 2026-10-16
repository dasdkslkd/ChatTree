const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');

const source = fs.readFileSync(path.join(__dirname, '../src/pages/MainPage.tsx'), 'utf8');

function testSelectedSubagentUsesItsOwnTranscriptSubscription() {
  assert.match(source, /useRunTranscript\(isPageVisible \? selectedSubagentRunId : null\)/);
  assert.match(source, /run\.kind !== 'subagent'[\s\S]*?streamManager\.resumeStream/);
  assert.match(source, /draft\.run\.kind === 'subagent'[\s\S]*?<TranscriptList/);
}

function testSubagentApprovalDoesNotOpenGenericRunStream() {
  const approvalHandler = source.match(/const runToolApprovalAction = useCallback\([\s\S]*?\n  \}, \[currentConversation\?\.id\]\);/);
  assert.ok(approvalHandler, 'MainPage should register tool approval handling');
  assert.match(approvalHandler[0], /if \(sourceRun\?\.kind === 'subagent'\) return;/);
}

testSelectedSubagentUsesItsOwnTranscriptSubscription();
testSubagentApprovalDoesNotOpenGenericRunStream();

console.log('main page side run attach tests passed');
