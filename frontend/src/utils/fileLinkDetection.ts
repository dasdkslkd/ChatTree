export const FILE_LINK_PREFIX = '#chattree-file-';
export const ABSOLUTE_FILE_PATH = /^(?:[A-Za-z]:[\\/]|\\\\|\/(?!\/)|~[\\/])/;

export function resolveFileLink(path: string, root?: string | null): string {
  return !root || ABSOLUTE_FILE_PATH.test(path) || path.startsWith('//')
    ? path : `${root.replace(/[\\/]+$/, '')}/${path}`;
}

export interface LinkRange {
  start: number;
  end: number;
  kind: 'url' | 'file' | 'email';
  value: string;
}

// 普通正文以空白和标点分隔；带空格的路径交给显式链接或独立行内代码。
const PATH_TOKEN = /(?<![\p{L}\p{N}_./\\:@%#?=-])(?:[A-Za-z]:[\\/]|\\\\|~[\\/]|\.{1,2}[\\/]|\/(?!\/)|[\p{L}\p{N}_.-]+[\\/])[^\s<>"'`|?*:#，。；：、！？（）「」『』【】[\]{}]+/gu;
const URL_TOKEN = /(?:https?:\/\/|www\.)[^\s<>"'`\u3000-\u303f\u3400-\u9fff\uff00-\uffef]+/gi;
const HAS_EXTENSION = /\.[A-Za-z][A-Za-z0-9]*$/;

function trimEnd(value: string): string {
  let result = value.replace(/[.,;:!?]+$/, '');
  for (;;) {
    const last = result.at(-1);
    const open = last === ')' ? '(' : last === ']' ? '[' : last === '}' ? '{' : null;
    if (!open || result.split(last!).length <= result.split(open).length) return result;
    result = result.slice(0, -1).replace(/[.,;:!?]+$/, '');
  }
}

export function isFilePath(value: string): boolean {
  if (!value || /[\r\n<>"`|?*]/.test(value)) return false;
  if (value.replace(/^[A-Za-z]:/, '').includes(':')) return false;
  if (ABSOLUTE_FILE_PATH.test(value) || /^\.{1,2}[\\/]/.test(value)) return true;
  // 无路径前缀时要求扩展名，且首段不能是带空格的命令文字。
  return HAS_EXTENSION.test(value) && !/\s/.test(value.split(/[\\/]/)[0]);
}

// 显式链接已给出目标边界，不再按普通正文的字符集截断。
// 在安全过滤之前转换为应用内文件链接，保留其余协议的默认过滤规则。
export function filePathFromHref(href: string): string | null {
  if (!href || /^[#?]/.test(href) || href.startsWith('//')) return null;
  try {
    if (/^file:\/\//i.test(href)) {
      const url = new URL(href);
      const path = decodeURIComponent(url.pathname);
      return url.hostname ? `//${url.hostname}${path}` : path.replace(/^\/([A-Za-z]:)/, '$1');
    }
    if (/^[A-Za-z][A-Za-z0-9+.-]*:/.test(href) && !/^[A-Za-z]:[\\/]/.test(href)) return null;
    return decodeURIComponent(href.split(/[?#]/, 1)[0]).replace(/:\d+(?::\d+)?$/, '') || null;
  } catch {
    return null;
  }
}

export function findLinkRanges(text: string): LinkRange[] {
  if (!/[\\/@]|www\./i.test(text)) return [];
  const results: LinkRange[] = [];
  // 未支持的协议也不能被局部识别成本地文件。
  const addresses = [...text.matchAll(/(?<![A-Za-z0-9+.-])[A-Za-z][A-Za-z0-9+.-]*:\/\/[^\s<>"'`]+/g)];
  for (const match of text.matchAll(URL_TOKEN)) {
    const start = match.index;
    if (start > 0 && /[\w@/]/.test(text[start - 1])) continue;
    const value = trimEnd(match[0]);
    try {
      const url = new URL(/^www\./i.test(value) ? `http://${value}` : value);
      if (url.hostname) results.push({ start, end: start + value.length, kind: 'url', value });
    } catch { /* 不把流式输出中的未完成地址变成链接。 */ }
  }
  for (const match of text.matchAll(PATH_TOKEN)) {
    const start = match.index;
    const value = trimEnd(match[0]);
    if (addresses.some((address) => start < address.index + address[0].length && start + value.length > address.index)) continue;
    if (results.some((range) => start < range.end && start + value.length > range.start)) continue;
    if (isFilePath(value)) results.push({ start, end: start + value.length, kind: 'file', value });
  }
  for (const match of text.matchAll(/(?<![\w.+-])[\w.+-]+@[\w-]+(?:\.[\w-]+)+/g)) {
    const start = match.index;
    const end = start + match[0].length;
    if (!results.some((range) => start < range.end && end > range.start)) {
      results.push({ start, end, kind: 'email', value: match[0] });
    }
  }
  return results.sort((a, b) => a.start - b.start);
}
