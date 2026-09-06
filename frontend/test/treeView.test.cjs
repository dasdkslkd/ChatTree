const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const ts = require('typescript');

const source = fs.readFileSync(path.join(__dirname, '../src/pages/TreeView.tsx'), 'utf8');
const styles = fs.readFileSync(path.join(__dirname, '../src/App.css'), 'utf8');

function testRootDetectionUsesBackendFlag() {
  assert.match(source, /return node\.is_root === true/);
  assert.doesNotMatch(source, /return !getTreeUserContent\(node\) && !node\.assistant_content/);
}

function testEmptyNonRootNodeGetsPlanContinuationLabel() {
  assert.match(source, /return node\.is_root \? '对话开始' : '计划续跑'/);
  assert.match(source, /getTreeNodePrimaryText\(treeNode\)/);
}

function testCompactNodeUsesItsSemanticTypeForLabel() {
  const parsed = ts.createSourceFile('TreeView.tsx', source, ts.ScriptTarget.Latest, true, ts.ScriptKind.TSX);
  const functions = parsed.statements.filter((node) => ts.isFunctionDeclaration(node)
    && ['getTreeUserContent', 'getTreeNodePrimaryText'].includes(node.name.text));
  const compiled = ts.transpileModule(functions.map((node) => node.getText(parsed)).join('\n'), {
    compilerOptions: { target: ts.ScriptTarget.ES2022 },
  }).outputText;
  const label = new Function('stripFileMention', `${compiled}; return getTreeNodePrimaryText;`)((text) => text);
  assert.equal(label({ user_subtype: 'compact_summary', user_content: '' }), '上下文压缩');
  assert.equal(label({ user_subtype: 'compact_summary', user_content: '压缩后的实际摘要' }), '上下文压缩');
  assert.equal(label({ user_subtype: null, user_content: '普通问题' }), '普通问题');
  assert.equal(label({ is_root: true }), '对话开始');
  assert.equal(label({ is_root: false }), '计划续跑');
}

function testActiveChatTargetRefreshesAndRendersInTree() {
  assert.match(source, /run\.kind === 'chat' && runNodeId/);
  assert.match(source, /loadTree\(conversationId\)/);
  assert.match(source, /activeChatRun\?\.content \|\| treeNode\.assistant_content/);
  assert.match(source, /className="tree-streaming-border"/);
  assert.match(source, /回复中/);
  assert.match(styles, /stroke-dasharray: 18 82/);
  assert.match(styles, /animation: tree-streaming-border-flow 1\.5s linear infinite/);
  assert.match(styles, /@media \(prefers-reduced-motion: reduce\)/);
}

testRootDetectionUsesBackendFlag();
testEmptyNonRootNodeGetsPlanContinuationLabel();
testCompactNodeUsesItsSemanticTypeForLabel();
testActiveChatTargetRefreshesAndRendersInTree();
console.log('treeView tests passed');
