import type { Element, Root } from 'hast';
import { SKIP, visit } from 'unist-util-visit';
import { FILE_LINK_PREFIX, filePathFromHref, findLinkRanges, isFilePath } from './fileLinkDetection';

function link(href: string, children: Element['children']): Element {
  return { type: 'element', tagName: 'a', properties: { href }, children };
}

function linkedText(value: string): Element['children'] {
  const nodes: Element['children'] = [];
  let cursor = 0;
  for (const range of findLinkRanges(value)) {
    if (cursor < range.start) nodes.push({ type: 'text', value: value.slice(cursor, range.start) });
    const href = range.kind === 'file'
      ? FILE_LINK_PREFIX + encodeURIComponent(range.value)
      : range.kind === 'email' ? `mailto:${range.value}`
        : /^www\./i.test(range.value) ? `http://${range.value}` : range.value;
    nodes.push(link(href, [{ type: 'text', value: range.value }]));
    cursor = range.end;
  }
  if (cursor < value.length) nodes.push({ type: 'text', value: value.slice(cursor) });
  return nodes;
}

export function rehypeLinks() {
  return (tree: Root) => {
    visit(tree, (node, index, parent) => {
      if (node.type === 'element') {
        // 代码块是完整代码，不能在引用或列表的递归处理中插入链接。
        if (['pre', 'script', 'style', 'textarea'].includes(node.tagName)) return SKIP;
        if (node.tagName === 'a') {
          const href = String(node.properties.href ?? '');
          const path = filePathFromHref(href);
          if (path) node.properties.href = FILE_LINK_PREFIX + encodeURIComponent(path);
          return SKIP;
        }
        if (node.tagName === 'code') {
          const child = node.children.length === 1 ? node.children[0] : null;
          if (child?.type === 'text') {
            const value = child.value;
            const href = /^www\./i.test(value) ? `http://${value}` : value;
            if (/^https?:\/\/[^\s<>]+$/i.test(href) && URL.canParse(href)) {
              node.children = [link(href, [child])];
            } else {
              const path = /^file:\/\//i.test(value) ? filePathFromHref(value) : isFilePath(value) ? value : null;
              if (path) node.children = [link(FILE_LINK_PREFIX + encodeURIComponent(path), [child])];
            }
          }
          return SKIP;
        }
      }
      if (node.type === 'text' && parent && index !== undefined) {
        const nodes = linkedText(node.value);
        parent.children.splice(index, 1, ...nodes);
        return [SKIP, index + nodes.length];
      }
    });
  };
}
