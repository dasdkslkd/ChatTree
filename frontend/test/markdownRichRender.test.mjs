import assert from 'node:assert/strict';
import { mkdir, readFile, rm, writeFile } from 'node:fs/promises';
import path from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';
import { build } from 'vite';
import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const projectRoot = path.resolve(__dirname, '..');
const tempDir = path.join(projectRoot, 'node_modules', '.tmp', 'markdown-rich-test');
const entryPath = path.join(tempDir, 'entry.tsx');
const outputDir = path.join(tempDir, 'dist');

await rm(tempDir, { recursive: true, force: true });
await mkdir(tempDir, { recursive: true });
await writeFile(
  entryPath,
  [
    "import MarkdownBasic from '@/components/markdown/MarkdownBasic';",
    "import MarkdownRich from '@/components/markdown/MarkdownRich';",
    "import { parseMarkdown } from '@/utils/markdownParser';",
    "import { createMarkdownParser } from '@/services/markdownWorker';",
    "export { MarkdownBasic, MarkdownRich, parseMarkdown, createMarkdownParser };",
    '',
  ].join('\n'),
  'utf8',
);

await build({
  root: projectRoot,
  logLevel: 'silent',
  configFile: false,
  plugins: [(await import('@vitejs/plugin-react')).default()],
  build: {
    ssr: entryPath,
    outDir: outputDir,
    emptyOutDir: true,
    rollupOptions: {
      external: ['react', 'react-dom', 'react-dom/server'],
      output: {
        format: 'esm',
        entryFileNames: 'entry.mjs',
      },
    },
  },
  resolve: {
    alias: {
      '@': path.join(projectRoot, 'src'),
    },
  },
});

const bundle = await import(pathToFileURL(path.join(outputDir, 'entry.mjs')).href);
const html = renderToStaticMarkup(
  React.createElement(bundle.MarkdownRich, null, [
    'Inline $\\int x\\,dx$',
    '',
    '\\[',
    '\\frac{1}{2}',
    '\\]',
    '',
    '<script>alert("x")</script><details><summary>ok</summary>body</details>',
  ].join('\n')),
);

assert.match(html, /katex/);
assert.doesNotMatch(html, /<script/i);
assert.match(html, /details/i);

const css = await readFile(path.join(projectRoot, 'src/App.css'), 'utf8');
assert.match(css, /\.prose \.katex-display/);

for (const Renderer of [bundle.MarkdownBasic, bundle.MarkdownRich]) {
  const rendered = renderToStaticMarkup(
    React.createElement(Renderer, null, '范围 8~15%、20~30%；~原文~；~~删除线~~；**加粗**；`8~15%`'),
  );
  assert.equal(
    rendered,
    '<p>范围 8~15%、20~30%；~原文~；<del>删除线</del>；<strong>加粗</strong>；<code>8~15%</code></p>',
  );
}

// 工作线程沿用同一个解析器，完整文本与流式中间状态都必须保持原渲染结果。
for (const text of [
  '# 标题\n\n段落 **加粗** 与 [引用][ref]\n\n[ref]: https://example.com',
  '| 列 1 | 列 2 |\n| --- | --- |\n| 甲 | 乙 |\n\n- [x] 完成\n- 嵌套\n  - 子项',
  '范围 8~15%；~~删除线~~；https://example.com\n\n> 引用\n> 第二行',
  '```typescript\nconst text = "未闭合代码块";\n',
  '**未闭合的加粗与 [链接](https://example.com',
  'Inline $\\int x\\,dx$\n\n\\[\n\\frac{1}{2}\n\\]',
  '<script>alert(1)</script><details><summary>标题</summary>内容</details>',
  '[危险链接](javascript:alert%281%29) 与 <img src="x" onerror="alert(1)">',
]) {
  const parsed = bundle.parseMarkdown(text);
  const Renderer = parsed.features.hasMath || parsed.features.hasRawHtml
    ? bundle.MarkdownRich : bundle.MarkdownBasic;
  const expected = renderToStaticMarkup(React.createElement(Renderer, null, text));
  const actual = renderToStaticMarkup(React.createElement(Renderer, { parsedTree: parsed.tree }, parsed.markdown));
  assert.equal(actual, expected, text);
}

const workers = [];
for (const source of [
  `普通段落保留。\n\n${'很长的正文🙂'.repeat(5000)}\n\n结尾段落保留。`,
  `**${'加粗内容'.repeat(4000)}** [末尾链接](https://example.com)`,
  `> ${'引用中的内容'.repeat(4000)}\n\n\`\`\`ts\nconst full = 1;\n\`\`\``,
  `普通 <em>${'原生标记中的正文'.repeat(3000)}</em> 结尾`,
]) {
  const parsed = bundle.parseMarkdown(source);
  const original = JSON.stringify(parsed.tree);
  assert.ok(parsed.previewTree);
  const Renderer = parsed.features.hasRawHtml ? bundle.MarkdownRich : bundle.MarkdownBasic;
  const html = renderToStaticMarkup(React.createElement(Renderer, { parsedTree: parsed.previewTree }, parsed.markdown));
  assert.ok(html.length < 20000, '超长文字段落的展示规模有界');
  assert.match(html, /…/);
  assert.equal(JSON.stringify(parsed.tree), original, '预览不能改写完整语法树');
  if (source.includes('末尾链接')) assert.match(html, /href="https:\/\/example.com"/);
  if (source.includes('普通段落')) assert.match(html, /普通段落保留。/);
  if (source.includes('const full')) assert.match(html, /const full = 1;/);
  if (source.includes('<em>')) assert.match(html, /<em>.*<\/em>/);
  assert.doesNotMatch(html, /\uFFFD/, '预览不拆开表情字符');
}
assert.equal(bundle.parseMarkdown('普通文字🙂'.repeat(500)).previewTree, null);
assert.equal(bundle.parseMarkdown('🙂'.repeat(8000)).previewTree, null);

const previousWorker = globalThis.Worker;
globalThis.Worker = class {
  sent = [];
  terminated = false;
  constructor() { workers.push(this); }
  postMessage(data) {
    if (this.waiting) { const receive = this.waiting; this.waiting = null; receive(data); }
    else this.sent.push(data);
  }
  terminate() { this.terminated = true; }
  async take() {
    return this.sent.shift() ?? await new Promise(resolve => { this.waiting = resolve; });
  }
  complete(request) {
    this.onmessage({ data: { id: request.id, ...bundle.parseMarkdown(request.source) } });
    return request.source;
  }
  async finish() { return this.complete(await this.take()); }
};
try {
  const aResults = [], bResults = [];
  const a = bundle.createMarkdownParser(result => aResults.push(result.source));
  const b = bundle.createMarkdownParser(result => bResults.push(result.source));
  assert.equal(workers.length, 1, '多个正文共用一个工作线程');
  const worker = workers[0];
  a.update('甲 1');
  for (let i = 2; i <= 100; i++) a.update(`甲 ${i}`);
  b.update('乙 1');
  assert.equal(worker.sent.length, 1, '解析期间不向工作线程堆积旧文本');
  assert.equal(await worker.finish(), '甲 1');
  const second = await worker.take();
  // 第二次解析提交后再追加，验证两个正文公平轮转。
  a.update('甲 101');
  assert.equal(worker.complete(second), '甲 100');
  assert.equal(await worker.finish(), '乙 1', '连续更新的正文不能饿死另一个正文');
  const cancelled = await worker.take();
  a.dispose();
  b.update('乙 2');
  assert.equal(worker.complete(cancelled), '甲 101');
  assert.deepEqual(aResults, ['甲 1', '甲 100'], '卸载后不再接收解析结果');
  assert.equal(await worker.finish(), '乙 2');
  assert.deepEqual(bResults, ['乙 1', '乙 2']);
  b.dispose();
  assert.equal(worker.terminated, true, '最后一个正文卸载后释放工作线程');
} finally {
  if (previousWorker === undefined) delete globalThis.Worker;
  else globalThis.Worker = previousWorker;
}

await rm(tempDir, { recursive: true, force: true });
console.log('markdownRichRender tests passed');
