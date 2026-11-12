import { rehypeLinks } from '../../utils/rehypeLinks';
import ReactMarkdown, { type Components } from 'react-markdown';
import type { Root } from 'mdast';
import { basicRemarkPlugins, remarkParsedTree } from '../../utils/markdownParser';

export interface MarkdownRendererProps {
  children: string;
  components?: Components;
  parsedTree?: Root;
}

export default function MarkdownBasic({ children, components, parsedTree }: MarkdownRendererProps) {
  return (
    <ReactMarkdown remarkPlugins={parsedTree ? [[remarkParsedTree, parsedTree]] : basicRemarkPlugins} rehypePlugins={[rehypeLinks]} components={components}>
      {children}
    </ReactMarkdown>
  );
}
