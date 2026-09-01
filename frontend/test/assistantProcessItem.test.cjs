const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');

const source = fs.readFileSync(
  path.join(__dirname, '../src/components/transcript/items/AssistantProcessItem.tsx'),
  'utf8',
);
const timelineSource = fs.readFileSync(
  path.join(__dirname, '../src/components/transcript/items/AssistantProcessTimeline.tsx'),
  'utf8',
);
const rendererSource = fs.readFileSync(
  path.join(__dirname, '../src/components/transcript/TranscriptItemRenderer.tsx'),
  'utf8',
);
const answerSource = fs.readFileSync(
  path.join(__dirname, '../src/components/transcript/items/AssistantAnswerItem.tsx'),
  'utf8',
);

function testAssistantProcessUsesTypedBlocksOnly() {
  assert.match(source, /const blocks = Array\.isArray\(item\.blocks\) \? item\.blocks : \[\]/);
  assert.match(source, /block\.type === 'tool_call'/);
  assert.match(source, /streaming: isLast && Boolean\(block\.streaming\)/);
  assert.doesNotMatch(source, /getActiveReasoningKey/);
  assert.doesNotMatch(source, /item\.props\?\.timeline|timeline\.length === 0 && !hasPersistedTimeline/);
  assert.doesNotMatch(source, /appendAssistantContinuations/);
}

function testRunTerminalStatusHasSingleRenderer() {
  assert.doesNotMatch(timelineSource, /getStreamStatusLabel|statusLabel|text-destructive/);
  assert.doesNotMatch(answerSource, /getStreamStatusText|statusLabel|text-destructive/);
  assert.match(timelineSource, /timeline\.length === 0 && props\.status === 'running'/);
  assert.match(rendererSource, /item\.status === 'stopped' \? '已停止'/);
  assert.match(rendererSource, /className="transcript-run-status/);
}

testAssistantProcessUsesTypedBlocksOnly();
testRunTerminalStatusHasSingleRenderer();

console.log('assistantProcessItem tests passed');
