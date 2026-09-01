import { lazy, Suspense, memo, useMemo } from 'react';
import { type Components } from 'react-markdown';
import MarkdownBasic from './markdown/MarkdownBasic';
import { fileLinkComponents } from './markdown/fileLinks';
import { CodeBlockWrapper } from './markdown/MarkdownView';
import { detectMarkdownFeatures } from '../utils/markdownFeatures';

const MarkdownRich = lazy(() => import('./markdown/MarkdownRich'));

// 默认组件：文件链接识别 + 代码块（表头/复制/语法高亮）
const defaultComponents: Components = { ...fileLinkComponents, pre: CodeBlockWrapper };

interface MarkdownContentProps {
  children: string;
  components?: Components;
  enableMermaid?: boolean;
}

function MarkdownContent({ children, components, enableMermaid = false }: MarkdownContentProps) {
  const features = useMemo(() => detectMarkdownFeatures(children), [children]);
  const shouldLoadMermaid = enableMermaid && features.hasMermaid;
  const mergedComponents: Components = useMemo(
    () => (components ? { ...defaultComponents, ...components } : defaultComponents),
    [components],
  );

  if (shouldLoadMermaid) {
    return (
      <Suspense fallback={<MarkdownBasic components={mergedComponents}>{children}</MarkdownBasic>}>
        <MarkdownRich components={mergedComponents} enableMermaid>{children}</MarkdownRich>
      </Suspense>
    );
  }

  if (features.hasMath || features.hasRawHtml) {
    return (
      <Suspense fallback={<MarkdownBasic components={mergedComponents}>{children}</MarkdownBasic>}>
        <MarkdownRich components={mergedComponents}>{children}</MarkdownRich>
      </Suspense>
    );
  }

  return (
    <MarkdownBasic components={mergedComponents}>{children}</MarkdownBasic>
  );
}

export default memo(MarkdownContent);
