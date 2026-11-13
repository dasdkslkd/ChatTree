const assert = require('node:assert/strict');
const { test } = require('node:test');
const fs = require('node:fs');
const path = require('node:path');
const ts = require('typescript');
require.extensions['.ts'] = function (module, filename) {
  module._compile(ts.transpileModule(fs.readFileSync(filename, 'utf8'), {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022, esModuleInterop: true },
  }).outputText, filename);
};
for (const name of ['client', 'leaseFetch', 'runs']) {
  const filename = path.resolve(__dirname, `../src/api/${name}.ts`);
  require.cache[filename] = { id: filename, filename, loaded: true, exports: {} };
}
const { terminalInputQueue } = require('../src/api/terminals.ts');
const tick = () => new Promise((resolve) => setImmediate(resolve));

test('按键和大段粘贴在慢连接中串行发送，失败不重放', async () => {
  const sent = [];
  let release;
  const errors = [];
  const queue = terminalInputQueue(async (data) => {
    sent.push(data);
    await new Promise((resolve) => { release = resolve; });
  }, (error) => errors.push(error));
  queue.push('a');
  queue.push('中'.repeat(70000));
  queue.push('\x03');
  assert.deepEqual(sent, ['a']);
  while (sent.join('').length < 70002) { release(); await tick(); }
  assert.equal(sent.join(''), 'a' + '中'.repeat(70000) + '\x03');
  assert.ok(sent.every((part) => part.length <= 32768));
  release(); await tick(); queue.close(); queue.push('不可发送');
  assert.equal(errors.length, 0);

  let attempts = 0;
  const failed = terminalInputQueue(async () => { attempts++; throw new Error('断线'); }, (error) => errors.push(error));
  failed.push('命令'); failed.push('后续输入'); await tick(); failed.push('不重试');
  assert.equal(attempts, 1);
  assert.equal(errors.length, 1);
});
