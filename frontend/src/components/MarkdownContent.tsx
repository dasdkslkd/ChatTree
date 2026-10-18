import { lazy, Suspense, memo, useMemo, useRef, useState, useEffect, startTransition } from 'react';
import { type Components } from 'react-markdown';
import MarkdownBasic from './markdown/MarkdownBasic';
import { fileLinkComponents } from './markdown/fileLinks';
import { CodeBlockWrapper } from './markdown/MarkdownView';
import { detectMarkdownFeatures } from '../utils/markdownFeatures';
import { createMarkdownParser } from '../services/markdownWorker';
import type { ParsedMarkdown } from '../utils/markdownParser';

const MarkdownRich = lazy(() => import('./markdown/MarkdownRich'));

// 默认组件：文件链接识别 + 代码块（表头/复制/语法高亮）
const defaultComponents: Components = { ...fileLinkComponents, pre: CodeBlockWrapper };

interface MarkdownContentProps {
  children: string;
  components?: Components;
  enableMermaid?: boolean;
  streaming?: boolean;
}

const MarkdownRenderer = memo(function MarkdownRenderer({ children, components, enableMermaid = false, parsed }: MarkdownContentProps & { parsed?: ParsedMarkdown }) {
  const features = useMemo(() => parsed?.features ?? detectMarkdownFeatures(children), [children, parsed]);
  const shouldLoadMermaid = enableMermaid && features.hasMermaid;
  const mergedComponents: Components = useMemo(
    () => (components ? { ...defaultComponents, ...components } : defaultComponents),
    [components],
  );

  if (shouldLoadMermaid) {
    return (
      <Suspense fallback={<MarkdownBasic components={mergedComponents} parsedTree={parsed?.tree}>{children}</MarkdownBasic>}>
        <MarkdownRich components={mergedComponents} parsedTree={parsed?.tree} enableMermaid>{children}</MarkdownRich>
      </Suspense>
    );
  }

  if (features.hasMath || features.hasRawHtml) {
    return (
      <Suspense fallback={<MarkdownBasic components={mergedComponents} parsedTree={parsed?.tree}>{children}</MarkdownBasic>}>
        <MarkdownRich components={mergedComponents} parsedTree={parsed?.tree}>{children}</MarkdownRich>
      </Suspense>
    );
  }

  return (
    <MarkdownBasic components={mergedComponents} parsedTree={parsed?.tree}>{children}</MarkdownBasic>
  );
});

function StreamingMarkdown({ children, ...props }: MarkdownContentProps) {
  const latest = useRef(children);
  const parser = useRef<ReturnType<typeof createMarkdownParser> | null>(null);
  const [parsed, setParsed] = useState<ParsedMarkdown | null>(null);
  const [expanded, setExpanded] = useState(false);
  const [error, setError] = useState<Error | null>(null);
  const visible = useMemo(() => parsed && !expanded && parsed.previewTree
    ? { ...parsed, tree: parsed.previewTree } : parsed, [parsed, expanded]);
  useEffect(() => {
    const current = createMarkdownParser((result) => {
      if (result instanceof Error) setError(result);
      else if (latest.current.startsWith(result.source)) startTransition(() => setParsed(result));
    });
    parser.current = current;
    return () => current.dispose();
  }, []);
  useEffect(() => {
    latest.current = children;
    parser.current!.update(children);
  }, [children]);
  if (error) throw error;
  if (!visible || !children.startsWith(visible.source)) return null;
  return <>
    {parsed?.previewTree && <div className="processed-fold">
      <button type="button" className="processed-fold-button" aria-expanded={expanded} onClick={() => setExpanded(!expanded)}>
        {expanded ? '收起较早正文' : '较早正文已收起，显示全部'}
      </button>
    </div>}
    <MarkdownRenderer {...props} parsed={visible}>{visible.markdown}</MarkdownRenderer>
  </>;
}

function MarkdownContent(props: MarkdownContentProps) {
  const streamed = useRef(false);
  streamed.current ||= Boolean(props.streaming);
  return streamed.current ? <StreamingMarkdown {...props} /> : <MarkdownRenderer {...props} />;
}

export default memo(MarkdownContent);
