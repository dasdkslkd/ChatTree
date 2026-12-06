const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');

const read = (relative) => fs.readFileSync(path.join(__dirname, '..', relative), 'utf8');

const providers = read('src/components/settings/sections/providers.tsx');
const prompts = read('src/components/settings/sections/prompts.tsx');

function testProviderDeleteUndo() {
  assert.doesNotMatch(providers, /deleteConfirmId/, 'provider deletion should not open a confirm dialog');
  assert.match(providers, /const \[deletedProvider, setDeletedProvider\]/, 'provider deletion should keep an undo snapshot');
  assert.match(providers, /const handleUndoDeleteProvider = async/, 'provider deletion should expose undo');
  assert.match(
    providers,
    /provider_configs: \{ \[deletedProvider\.id\]: deletedProvider\.config \}/,
    'undo should recreate the provider through PUT /config',
  );
  assert.match(
    providers,
    /\.\.\.deletedProvider\.settings/,
    'undo should restore the provider settings captured when deleting it',
  );
  assert.match(providers, /已删除「/, 'provider deletion should show inline undo feedback');
  assert.match(providers, />\s*撤销\s*</, 'provider deletion should offer undo');
}

function testPromptDeleteUndo() {
  assert.doesNotMatch(prompts, /deleteDialogOpen|promptToDelete/, 'prompt deletion should not open a confirm dialog');
  assert.match(prompts, /const \[deletedPrompt, setDeletedPrompt\]/, 'prompt deletion should keep the full prompt for undo');
  assert.match(prompts, /await promptApi\.load\(prompt\.id\)/, 'prompt deletion should load full content before deleting');
  assert.match(prompts, /await promptApi\.save\(deletedPrompt\)/, 'undo should recreate the prompt');
  assert.match(prompts, /const handleUndoDeletePrompt = async/, 'prompt deletion should expose undo');
  assert.match(prompts, /已删除「/, 'prompt deletion should show inline undo feedback');
  assert.match(prompts, />\s*撤销\s*</, 'prompt deletion should offer undo');
}

testProviderDeleteUndo();
testPromptDeleteUndo();
console.log('settings delete undo tests passed');
