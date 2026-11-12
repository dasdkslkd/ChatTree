import { rehypeLinks } from '../../utils/rehypeLinks';
import ReactMarkdown, { type Options } from 'react-markdown';
import rehypeRaw from 'rehype-raw';
import rehypeSanitize from 'rehype-sanitize';
import rehypeKatex from 'rehype-katex';
import { rehypeMermaid } from 'react-markdown-mermaid';
import 'katex/dist/katex.min.css';
import { normalizeMathDelimiters } from '../../utils/normalizeMathDelimiters';
import { richRemarkPlugins, remarkParsedTree } from '../../utils/markdownParser';
import type { MarkdownRendererProps } from './MarkdownBasic';

const katexOptions = { throwOnError: false, trust: false };

export default function MarkdownRich({ children, components, parsedTree, enableMermaid = false }: MarkdownRendererProps & { enableMermaid?: boolean }) {
  const rehypePlugins: NonNullable<Options['rehypePlugins']> = [
    rehypeRaw,
    rehypeLinks,
    rehypeSanitize,
    [rehypeKatex, katexOptions],
  ];
  if (enableMermaid) rehypePlugins.push(rehypeMermaid as never);
  return (
    <ReactMarkdown
      remarkPlugins={parsedTree ? [[remarkParsedTree, parsedTree]] : richRemarkPlugins}
      rehypePlugins={rehypePlugins}
      components={components}
    >
      {parsedTree ? children : normalizeMathDelimiters(children)}
    </ReactMarkdown>
  );
}
