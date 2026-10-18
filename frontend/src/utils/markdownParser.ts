import type { PhrasingContent, Root } from 'mdast';
import { unified, type Processor, type PluggableList } from 'unified';
import remarkParse from 'remark-parse';
import remarkGfm from 'remark-gfm';
import remarkMath from 'remark-math';
import { visit } from 'unist-util-visit';
import { detectMarkdownFeatures } from './markdownFeatures';
import { normalizeMathDelimiters } from './normalizeMathDelimiters';

export const basicRemarkPlugins: PluggableList = [[remarkGfm, { singleTilde: false }]];
export const richRemarkPlugins: PluggableList = [...basicRemarkPlugins, remarkMath];
const basicParser = unified().use(remarkParse).use(basicRemarkPlugins);
const richParser = unified().use(remarkParse).use(richRemarkPlugins);

function previewParagraphs(tree: Root): Root | null {
  const limit = 8000;
  const oversized = new Set<number>();
  let index = 0;
  visit(tree, 'paragraph', (paragraph) => {
    let length = 0;
    visit(paragraph, 'text', (text) => { length += Array.from(text.value).length; });
    if (length > limit) oversized.add(index);
    index += 1;
  });
  if (oversized.size === 0) return null;
  const preview = structuredClone(tree);
  index = 0;
  visit(preview, 'paragraph', (paragraph) => {
    if (!oversized.has(index++)) return;
    let remaining = limit;
    let omitted = false;
    const takeTail = (children: PhrasingContent[]): PhrasingContent[] => [...children].reverse().flatMap((child) => {
      // 原生标记可能跨越文字节点，保留成对标记供现有 HTML 管线处理。
      if (child.type === 'html') return [child];
      if (remaining === 0) { omitted = true; return []; }
      if ('children' in child) return [{ ...child, children: takeTail(child.children) } as PhrasingContent];
      if (child.type === 'text') {
        const characters = Array.from(child.value);
        const value = characters.slice(-remaining).join('');
        omitted ||= characters.length > remaining;
        remaining -= Math.min(characters.length, remaining);
        return [{ ...child, value }];
      }
      remaining -= 1;
      return [child];
    }).reverse();
    const children = takeTail(paragraph.children);
    if (omitted) paragraph.children = [{ type: 'text', value: '…' }, ...children];
  });
  return preview;
}

export function parseMarkdown(source: string) {
  const features = detectMarkdownFeatures(source);
  const rich = features.hasMath || features.hasRawHtml || features.hasMermaid;
  const markdown = rich ? normalizeMathDelimiters(source) : source;
  const tree = (rich ? richParser : basicParser).parse(markdown);
  return { source, markdown, features, tree, previewTree: previewParagraphs(tree) };
}

export type ParsedMarkdown = ReturnType<typeof parseMarkdown>;

// 保留 ReactMarkdown 的转换、组件和安全规则，只替换已经在工作线程完成的解析。
export function remarkParsedTree(this: Processor, tree: Root) {
  this.parser = () => tree;
}
