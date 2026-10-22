const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');

const read = (relative) => fs.readFileSync(path.join(__dirname, '..', relative), 'utf8');

const inline = read('src/components/ui/inline-confirm-input.tsx');
const providers = read('src/components/settings/sections/providers.tsx');
const prompts = read('src/components/settings/sections/prompts.tsx');
const projects = read('src/components/settings/sections/projects.tsx');
const mcp = read('src/components/settings/sections/mcp.tsx');
const ssh = read('src/components/settings/sections/ssh.tsx');
const devEnvironment = read('src/components/settings/sections/dev_environment.tsx');
const promptStore = read('src/store/promptStore.ts');

function testInlineConfirmComponent() {
  assert.match(inline, /const dirty = draft !== value/, 'inline confirm should detect dirty drafts');
  assert.match(inline, /export function InlineConfirmInput/, 'inline confirm should provide an input variant');
  assert.match(inline, /export function InlineConfirmTextarea/, 'inline confirm should provide a textarea variant');
  assert.match(inline, /aria-label="确认修改"/, 'inline confirm should expose a confirm button');
}

function testProviders() {
  assert.match(providers, /const handleSaveProvider = async/, 'provider dialog should keep one explicit save handler');
  assert.match(providers, /<Dialog open=\{editDialogOpen\}/, 'provider editing should use a dialog');
  assert.match(providers, /保存\s*<\/Button>/, 'provider dialog should expose a save button');
  assert.doesNotMatch(providers, /<InlineConfirmInput/, 'provider fields should not save inline');
  assert.doesNotMatch(providers, /max-h-\[88vh\] overflow-y-auto/, 'provider dialog should not scroll as a whole');
  assert.match(providers, /const handleUndoDeleteProvider = async/, 'provider deletion should keep undo');
}

function testPrompts() {
  assert.match(prompts, /const persistPrompt = async/, 'prompt edits should persist through one helper');
  assert.match(prompts, /<InlineConfirmInput/, 'prompt title should use inline confirmation');
  assert.match(prompts, /<InlineConfirmTextarea/, 'prompt content should use inline confirmation');
  assert.match(prompts, /isNew \? \(/, 'new prompts should keep an explicit create action');
}

function testProjects() {
  assert.doesNotMatch(projects, /handleSaveProject/, 'project panel should not keep a page-level save handler');
  assert.match(projects, /const persistProject = async/, 'project controls should persist through one helper');
  assert.match(projects, /onCheckedChange=\{\(checked\) => void persistProject/, 'project switches should save on click');
  assert.doesNotMatch(projects, />重置</, 'project panel should not keep a reset button');
}

function testMcp() {
  assert.doesNotMatch(mcp, /const handleSave = async/, 'MCP should not keep a page-level save handler');
  assert.match(mcp, /const persistTools = async/, 'MCP changes should persist through one helper');
  assert.match(mcp, /const updateServer =/, 'MCP server controls should share one change entry');
  assert.match(mcp, /<InlineConfirmInput/, 'MCP text fields should use inline confirmation');
  assert.match(mcp, /<InlineConfirmTextarea/, 'MCP textareas should use inline confirmation');
  assert.match(mcp, /const handleUndoDeleteServer = async/, 'MCP server deletion should offer undo');
  assert.doesNotMatch(mcp, />重置</, 'MCP should not keep a reset button');
}

function testSsh() {
  assert.match(ssh, /const handleSaveText = async/, 'SSH config should save through one helper');
  assert.match(ssh, /<InlineConfirmTextarea/, 'SSH config textarea should use inline confirmation');
  assert.doesNotMatch(ssh, />保存</, 'SSH config should not keep a save button');
}

function testDevEnvironment() {
  assert.match(devEnvironment, /const persistDevEnvironment = async/, 'dev environment changes should persist through one helper');
  assert.match(devEnvironment, /<InlineConfirmInput/, 'dev environment names should use inline confirmation');
  assert.doesNotMatch(devEnvironment, />重置</, 'dev environment should not keep a reset button');
  assert.doesNotMatch(devEnvironment, />保存</, 'dev environment should not keep a save button');
}

function testPromptStore() {
  assert.match(promptStore, /currentPrompt: \{ \.\.\.data \}/, 'saving a prompt should refresh the selected prompt');
  assert.doesNotMatch(promptStore, /保存失败静默/, 'prompt save errors should reach the caller');
}

testInlineConfirmComponent();
testProviders();
testPrompts();
testProjects();
testMcp();
testSsh();
testDevEnvironment();
testPromptStore();
console.log('settings inline-save tests passed');
