import { useEffect, useMemo, useState } from 'react';
import { parsePatch, type StructuredPatch } from 'diff';
import { RefreshCw } from 'lucide-react';
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from './ui/select';
import { filesApi } from '../api/files';
import { messageApi, type FileSnapshot } from '../api/message';
import type { TranscriptItem } from '../types/transcript';
import { FileDiff } from './transcript/items/FileDiffView';
import { diffStats, snapshotDiffs } from './transcript/items/toolCallFormatting';
import { getLastTurnToolResultIds } from '../utils/transcriptItems';

export function ReviewPanel({ conversationId, items, roots }: {
  conversationId?: string;
  items: TranscriptItem[];
  roots: string[];
}) {
  const [scope, setScope] = useState<'turn' | 'uncommitted'>('turn');
  const [revision, setRevision] = useState(0);
  const resultIdsKey = JSON.stringify(getLastTurnToolResultIds(items));
  const toolRevision = items.flatMap((item) => item.type === 'assistant_process'
    ? item.blocks.flatMap((block) => block.type === 'tool_call' && ['edit', 'write', 'patch', 'shell', 'wait_command'].includes(block.tool_name) && block.tool_result_id ? [block.tool_result_id] : []) : []).join(':');
  const rootsKey = JSON.stringify(roots);
  const queryKey = JSON.stringify([scope, conversationId, scope === 'turn' ? resultIdsKey : [rootsKey, toolRevision], revision]);
  const [loaded, setLoaded] = useState<{ key: string; diffs: StructuredPatch[]; message?: string } | null>(null);
  const loading = loaded?.key !== queryKey;

  useEffect(() => {
    let cancelled = false;
    async function load() {
      if (scope === 'uncommitted') {
        const workspaces = JSON.parse(rootsKey) as string[];
        if (!workspaces.length) return { diffs: [], message: '请先选择项目工作区' };
        const responses = await Promise.all(workspaces.map((path) => filesApi.diff(path)));
        return {
          diffs: responses.flatMap((response) => parsePatch(response.patch).map((diff) => ({
            ...diff,
            oldFileName: diff.oldFileName === '/dev/null' ? diff.oldFileName : `${response.path}/${diff.oldFileName?.replace(/^[ab]\//, '')}`,
            newFileName: diff.newFileName === '/dev/null' ? diff.newFileName : `${response.path}/${diff.newFileName?.replace(/^[ab]\//, '')}`,
            isGit: false,
          }))),
          message: responses.every((response) => !response.is_git_repository) ? '当前工作区未使用 Git 版本控制' : undefined,
        };
      }
      const ids = JSON.parse(resultIdsKey) as string[];
      if (!conversationId || !ids.length) return { diffs: [], message: '上一轮暂无文件变更' };
      const slices = await Promise.all(ids.map((id) => messageApi.getToolResult(conversationId, id, 0, 1)));
      const snapshot: Record<string, FileSnapshot> = {};
      for (const slice of slices) {
        for (const [path, entry] of Object.entries(slice.diff_before || {})) {
          snapshot[path] = snapshot[path] ? { ...snapshot[path], after: entry.after } : { ...entry };
        }
      }
      return { diffs: snapshotDiffs(snapshot), message: Object.keys(snapshot).length ? undefined : '上一轮暂无已保存的文件变更' };
    }
    void load()
      .then((result) => { if (!cancelled) setLoaded({ key: queryKey, ...result }); })
      .catch(() => { if (!cancelled) setLoaded({ key: queryKey, diffs: [], message: '加载审查变更失败' }); });
    return () => { cancelled = true; };
  }, [conversationId, queryKey, resultIdsKey, rootsKey, scope]);

  const diffs = useMemo(() => loading ? [] : loaded.diffs, [loaded, loading]);
  const { added, removed } = diffStats(diffs);
  return (
    <section className="review-panel" aria-label="文件变更审查">
      <div className="review-toolbar">
        <Select value={scope} onValueChange={(value) => setScope(value as 'turn' | 'uncommitted')}>
          <SelectTrigger size="sm" className="max-w-full text-xs" aria-label="审查范围"><SelectValue /></SelectTrigger>
          <SelectContent position="popper" align="start">
            <SelectItem value="turn">上一轮</SelectItem>
            <SelectItem value="uncommitted">未提交修改</SelectItem>
          </SelectContent>
        </Select>
        <span className="tc-diff-meta" aria-label={`共新增 ${added} 行，删除 ${removed} 行`}>
          <span className="tc-diff-add">+{added}</span><span className="tc-diff-del">-{removed}</span>
        </span>
        <button type="button" className="ml-auto p-1 text-[var(--fg-tertiary)]" aria-label="刷新审查" onClick={() => setRevision((value) => value + 1)}><RefreshCw className="h-3.5 w-3.5" /></button>
      </div>
      <div className="review-files custom-scrollbar">
        {loading ? <div className="tc-empty">加载变更中...</div> : !diffs.length ? (
          <div className="tc-empty">{loaded?.message || (scope === 'turn' ? '上一轮暂无文件变更' : '暂无未提交修改')}</div>
        ) : diffs.map((diff) => <FileDiff key={`${diff.oldFileName}:${diff.newFileName}`} diff={diff} />)}
      </div>
    </section>
  );
}
