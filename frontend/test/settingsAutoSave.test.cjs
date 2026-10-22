const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');

const read = (relative) => fs.readFileSync(path.join(__dirname, '..', relative), 'utf8');

const builtin = read('src/components/settings/sections/builtin_tools.tsx');
const capabilities = read('src/components/settings/sections/capabilities.tsx');

function testBuiltinToolsAutoSave() {
  assert.match(builtin, /const persistTools = useCallback/, 'builtin tools should persist through one helper');
  assert.match(builtin, /configApi\.update\(\{ tools: committed \}\)/, 'builtin tools should save through PUT /config');
  assert.match(
    builtin,
    /window\.setTimeout\(\(\) => \{ void persistTools\(toolsForm\); \}, 400\)/,
    'builtin tools should debounce auto-save',
  );
  assert.doesNotMatch(builtin, />保存</, 'builtin tools should not require a save button');
  assert.doesNotMatch(builtin, />重置</, 'builtin tools should not require a reset button');
}

function testCapabilitiesAgentsAutoSave() {
  assert.match(capabilities, /const persistAgents = useCallback/, 'agent visibility should persist through one helper');
  assert.match(capabilities, /configApi\.update\(\{ tools: committed \}\)/, 'agent visibility should save through PUT /config');
  assert.match(
    capabilities,
    /onValueChange=\{\(value\) => \{ void persistAgents\(/,
    'agent mode should save on change',
  );
  assert.doesNotMatch(capabilities, /handleSaveAgents/, 'agent visibility should not keep the manual save handler');
  assert.doesNotMatch(capabilities, />保存</, 'agent visibility should not require a save button');
}

testBuiltinToolsAutoSave();
testCapabilitiesAgentsAutoSave();
console.log('settings auto-save tests passed');
