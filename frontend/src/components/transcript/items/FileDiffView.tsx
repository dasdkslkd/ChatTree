import { useEffect, useMemo, useState } from 'react';
import { parsePatch, structuredPatch, type StructuredPatch } from 'diff';
import { ChevronRight, FileText } from 'lucide-react';
import { messageApi, type ToolResultSlice } from '../../../api/message';
import { snapshotDiffs, diffStats } from './toolCallFormatting';

export function FileDiff({ diff, defaultOpen = true }: { diff: StructuredPatch; defaultOpen?: boolean }) {
  const { added, removed } = diffStats([diff]);
  const rawPath = (diff.newFileName === '/dev/null' ? diff.oldFileName : diff.newFileName) || diff.oldFileName || '';
  const path = diff.isGit ? rawPath.replace(/^[ab]\//, '') : rawPath;
  const split = Math.max(path.lastIndexOf('/'), path.lastIndexOf('\\'));
  let previousEnd = 1;
  return (
    <details className="tc-file-diff" open={defaultOpen}>
      <summary className="tc-diff-toolbar">
        <ChevronRight className="tc-diff-chevron" />
        <FileText className="tc-diff-file-icon" />
        <span className="tc-diff-path"><span>{path.slice(0, split + 1)}</span>{path.slice(split + 1)}</span>
        <span className="tc-diff-meta" aria-label={`新增 ${added} 行，删除 ${removed} 行`}>
          <span className="tc-diff-add">+{added}</span>
          <span className="tc-diff-del">-{removed}</span>
        </span>
      </summary>
      <div className="tc-diff-body custom-scrollbar">
        {diff.isBinary ? <div className="tc-empty">二进制文件已修改</div> : diff.hunks.length === 0 ? (
          <div className="tc-empty">{diff.isCreate ? '新建空文件' : diff.isDelete ? '文件已删除' : '文件属性已修改'}</div>
        ) : diff.hunks.map((hunk, hunkIndex) => {
          let oldLine = hunk.oldStart;
          let newLine = hunk.newStart;
          const skipped = hunk.oldStart - previousEnd;
          previousEnd = hunk.oldStart + hunk.oldLines;
          return (
            <div key={hunkIndex}>
              {skipped > 0 && <div className="tc-diff-line-gap">{skipped} 行未修改</div>}
              {hunk.lines.map((line, index) => {
                const mark = line[0];
                if (mark === '\\') return <div key={index} className="tc-diff-line-gap">文件末尾无换行</div>;
                const kind = mark === '+' ? 'add' : mark === '-' ? 'del' : 'ctx';
                const oldNumber = mark === '+' ? '' : oldLine++;
                const newNumber = mark === '-' ? '' : newLine++;
                return (
                  <div key={index} className={`tc-diff-line tc-diff-line-${kind}`}>
                    <span className="tc-diff-number">{oldNumber}</span>
                    <span className="tc-diff-number">{newNumber}</span>
                    <span className="tc-diff-mark">{mark === ' ' ? '' : mark}</span>
                    <span className="tc-diff-text">{line.slice(1)}</span>
                  </div>
                );
              })}
            </div>
          );
        })}
      </div>
    </details>
  );
}

export function FileDiffView({ path, toolResultId, conversationId, args }: {
  path: string;
  toolResultId?: string;
  conversationId?: string;
  args: Record<string, unknown>;
}) {
  const [loaded, setLoaded] = useState<{ id: string; slice?: ToolResultSlice; error?: string } | null>(null);
  useEffect(() => {
    if (!toolResultId || !conversationId) return;
    let cancelled = false;
    messageApi.getToolResult(conversationId, toolResultId, 0, 1)
      .then((slice) => { if (!cancelled) setLoaded({ id: toolResultId, slice }); })
      .catch(() => { if (!cancelled) setLoaded({ id: toolResultId, error: '加载变更记录失败' }); });
    return () => { cancelled = true; };
  }, [conversationId, toolResultId]);

  const diffs = useMemo(() => {
    if (toolResultId) return loaded?.id === toolResultId ? snapshotDiffs(loaded.slice?.diff_before || {}) : [];
    if (typeof args.patch === 'string') return parsePatch(args.patch);
    if (typeof args.content === 'string') return snapshotDiffs({ [path]: { before: '', after: args.content, existed: false } });
    if (Array.isArray(args.replacements)) return args.replacements.map((entry) => {
      const replacement = entry as { old: string; new: string };
      return structuredPatch(path, path, replacement.old, replacement.new, undefined, undefined, { context: 3 });
    });
    return [];
  }, [args, loaded, path, toolResultId]);

  if (toolResultId && loaded?.id !== toolResultId) return <div className="tc-empty">加载变更中...</div>;
  if (loaded?.error) return <div className="tc-empty">{loaded.error}</div>;
  if (!diffs.length) return <div className="tc-empty">{toolResultId ? '暂无文件变更记录' : '等待执行后展示变更'}</div>;
  return <>{diffs.map((diff, index) => <FileDiff key={`${diff.newFileName}:${index}`} diff={diff} />)}</>;
}
