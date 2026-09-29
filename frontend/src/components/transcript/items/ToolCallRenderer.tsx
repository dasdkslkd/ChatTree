import { useEffect, useMemo, useState, type ReactNode } from 'react';
import {
  Bot,
  Check,
  ChevronRight,
  ClipboardList,
  Copy,
  FileText,
  FileSearch,
  Globe,
  Pencil,
  Search,
  Terminal,
  Wrench,
  X,
  type LucideIcon,
} from 'lucide-react';
import { cn } from '@/lib/utils';
import { messageApi } from '../../../api/message';
import MarkdownContent from '../../MarkdownContent';
import { FileDiffView } from './FileDiffView';
import type { ToolRenderItem } from './AssistantProcessTimeline';
import {
  asArray,
  asNumber,
  asObject,
  asString,
  getErrorMessage,
  truncate,
  tryParseJSON,
  type ToolArgs,
  type ToolResult,
  type ToolStatus,
} from './toolCallFormatting';

interface ToolSpec {
  icon: LucideIcon;
  detail: (
    args: ToolArgs,
    result: ToolResult,
    status: ToolStatus,
    toolResultId?: string,
    conversationId?: string,
  ) => ReactNode;
}

function CopyButton({ text, label, variant = 'default' }: { text: string; label: string; variant?: 'default' | 'subtle' }) {
  const [copied, setCopied] = useState(false);
  if (!text) return null;
  const handleCopy = () => {
    void navigator.clipboard.writeText(text);
    setCopied(true);
    setTimeout(() => setCopied(false), 2000);
  };
  return (
    <button
      type="button"
      className={cn('tc-copy', variant === 'subtle' && 'tc-copy-subtle')}
      onClick={handleCopy}
      aria-label={label}
    >
      {copied ? <Check className="h-3 w-3" /> : <Copy className="h-3 w-3" />}
      <span>{copied ? '已复制' : label}</span>
    </button>
  );
}

function MetaRow({ items }: { items: Array<{ label: string; value: ReactNode; tone?: 'default' | 'error' | 'muted' }> }) {
  const visible = items.filter((item) => item.value !== null && item.value !== undefined && item.value !== '');
  if (visible.length === 0) return null;
  return (
    <div className="tc-meta">
      {visible.map((item, index) => (
        <span key={index} className={cn('tc-meta-item', item.tone === 'error' && 'tc-meta-error', item.tone === 'muted' && 'tc-meta-muted')}>
          <span className="tc-meta-label">{item.label}</span>
          <span className="tc-meta-value">{item.value}</span>
        </span>
      ))}
    </div>
  );
}

function PreBlock({ children, variant = 'output', maxHeight = 240 }: { children: ReactNode; variant?: 'cmd' | 'output' | 'error'; maxHeight?: number }) {
  return (
    <pre
      className={cn('tc-pre', variant === 'cmd' && 'tc-pre-cmd', variant === 'error' && 'tc-pre-error')}
      style={{ maxHeight }}
    >
      {children}
    </pre>
  );
}

function EmptyState({ text }: { text: string }) {
  return <div className="tc-empty">{text}</div>;
}

function shellSpec(): ToolSpec {
  return {
    icon: Terminal,
    detail: (args, result, status) => {
      const command = asString(args.command);
      const cwd = asString(args.cwd);
      const errorMessage = getErrorMessage(result);
      const exitCode = result ? asNumber(result.exit_code) : null;
      const duration = result ? asNumber(result.duration_seconds) : null;
      const commandRunId = result
        ? asString(result.command_run_id)
        : asString(args.command_run_id);
      const resultStatus = result ? asString(result.status) : '';
      const waitExpired = result?.wait_expired === true;
      const stdout = result ? asString(result.stdout) : '';
      const stderr = result ? asString(result.stderr) : '';
      const hasError = exitCode !== null && exitCode !== 0;
      return (
        <>
          {command && (
            <>
              <CopyButton text={command} label="复制命令" />
              <PreBlock variant="cmd">{command}</PreBlock>
            </>
          )}
          {status === 'running' && !result && <EmptyState text="命令执行中..." />}
          {result && !resultStatus && commandRunId && <EmptyState text="命令已转入后台运行" />}
          {waitExpired && <EmptyState text="本次等待已超时，命令仍在运行" />}
          {result && (
            <MetaRow
              items={[
                { label: '状态', value: resultStatus ? agentStatusLabel(result) : '' },
                { label: '退出码', value: exitCode === null ? '' : String(exitCode), tone: hasError ? 'error' : 'default' },
                { label: 'cwd', value: cwd && cwd !== '.' ? cwd : '' },
                { label: '运行 ID', value: commandRunId },
                { label: '耗时', value: duration === null ? '' : `${duration.toFixed(2)}s` },
              ]}
            />
          )}
          {stdout && (
            <>
              <CopyButton text={stdout} label="复制 stdout" variant="subtle" />
              <PreBlock variant="output">{stdout}</PreBlock>
            </>
          )}
          {stderr && (
            <>
              <CopyButton text={stderr} label="复制 stderr" variant="subtle" />
              <PreBlock variant="error">{stderr}</PreBlock>
            </>
          )}
          {errorMessage && <PreBlock variant="error">{errorMessage}</PreBlock>}
          {result && !stdout && !stderr && !errorMessage && exitCode === 0 && <EmptyState text="命令执行完成（无输出）" />}
        </>
      );
    },
  };
}

function grepSpec(): ToolSpec {
  return {
    icon: Search,
    detail: (args, result, status) => {
      const pattern = asString(args.pattern);
      const path = asString(args.path);
      const output = asString(args.output) || asString(result?.output) || 'files';
      const errorMessage = getErrorMessage(result);
      if (errorMessage) {
        return (
          <>
            {pattern && <PreBlock variant="cmd">/{pattern}/</PreBlock>}
            <PreBlock variant="error">{errorMessage}</PreBlock>
          </>
        );
      }
      const matches = asArray(result?.matches).map((item) => asObject(item) || {});
      const files = asArray(result?.files).map((item) => asString(item));
      const counts = asArray(result?.counts).map((item) => asObject(item) || {});
      const count = asNumber(result?.count) ?? 0;
      const truncated = Boolean(result?.truncated);
      const nextOffset = asNumber(result?.next_offset);
      return (
        <>
          <MetaRow
            items={[
              { label: '正则', value: pattern, tone: 'muted' },
              { label: 'cwd', value: path && path !== '.' ? path : '' },
              { label: '模式', value: output },
              { label: '匹配', value: count > 0 ? String(count) : '', tone: 'muted' },
            ]}
          />
          {status === 'running' && !result && <EmptyState text="搜索中..." />}
          {output === 'content' && matches.length > 0 && (
            <div className="tc-match-list custom-scrollbar">
              {matches.map((match, index) => {
                const matchPath = asString(match.path);
                const matchLine = asNumber(match.line);
                const matchText = asString(match.text);
                const matchType = asString(match.type);
                return (
                  <div key={`${matchPath}:${matchLine ?? index}`} className={cn('tc-match-item', matchType === 'context' && 'tc-match-context')}>
                    <span className="tc-match-path">{matchPath}</span>
                    {matchLine !== null && <span className="tc-match-line">:{matchLine}</span>}
                    <span className="tc-match-text">{matchText}</span>
                  </div>
                );
              })}
            </div>
          )}
          {output === 'files' && files.length > 0 && (
            <div className="tc-file-list custom-scrollbar">
              {files.map((file, index) => (
                <div key={`${file}:${index}`} className="tc-file-item">{file}</div>
              ))}
            </div>
          )}
          {output === 'count' && counts.length > 0 && (
            <div className="tc-file-list custom-scrollbar">
              {counts.map((item, index) => {
                const cPath = asString(item.path);
                const cCount = asNumber(item.count);
                return (
                  <div key={`${cPath}:${index}`} className="tc-file-item">
                    <span className="tc-match-path">{cPath}</span>
                    {cCount !== null && <span className="tc-match-line"> · {cCount}</span>}
                  </div>
                );
              })}
            </div>
          )}
          {result && count === 0 && !errorMessage && <EmptyState text="无匹配结果" />}
          {truncated && nextOffset !== null && (
            <div className="tc-truncated">结果已截断，next_offset={nextOffset}</div>
          )}
        </>
      );
    },
  };
}

function globSpec(): ToolSpec {
  return {
    icon: FileSearch,
    detail: (args, result, status) => {
      const patterns = asArray(args.patterns).map((item) => asString(item)).filter(Boolean);
      const singlePattern = asString(args.pattern);
      const path = asString(args.path);
      const sort = asString(args.sort);
      const errorMessage = getErrorMessage(result);
      if (errorMessage) {
        return <PreBlock variant="error">{errorMessage}</PreBlock>;
      }
      const files = asArray(result?.files).map((item) => asString(item)).filter(Boolean);
      const count = asNumber(result?.count) ?? files.length;
      const truncated = Boolean(result?.truncated);
      const nextOffset = asNumber(result?.next_offset);
      const totalKnown = result ? result.total_known : undefined;
      const observed = asNumber(result?.observed_count);
      return (
        <>
          <MetaRow
            items={[
              { label: '模式', value: singlePattern || patterns.join(', '), tone: 'muted' },
              { label: 'cwd', value: path && path !== '.' ? path : '' },
              { label: '排序', value: sort && sort !== 'discovery' ? sort : '' },
              { label: '文件数', value: count > 0 ? String(count) : '', tone: 'muted' },
              { label: '已观察', value: observed !== null && totalKnown === false ? String(observed) : '' },
            ]}
          />
          {status === 'running' && !result && <EmptyState text="搜索中..." />}
          {files.length > 0 && (
            <div className="tc-file-list custom-scrollbar">
              {files.map((file, index) => (
                <div key={`${file}:${index}`} className="tc-file-item">{file}</div>
              ))}
            </div>
          )}
          {result && files.length === 0 && !errorMessage && <EmptyState text="无匹配文件" />}
          {truncated && nextOffset !== null && (
            <div className="tc-truncated">结果已截断，next_offset={nextOffset}</div>
          )}
        </>
      );
    },
  };
}

function readSpec(): ToolSpec {
  return {
    icon: FileText,
    detail: (_args, result, status) => {
      const errorMessage = getErrorMessage(result);
      if (errorMessage) {
        return <PreBlock variant="error">{errorMessage}</PreBlock>;
      }
      const filesField = result ? asArray(result.files).map((item) => asObject(item)).filter(Boolean) : [];
      const singleFile = result && !Array.isArray(result.files) ? result : null;
      const renderFile = (file: ToolResult, index: number) => {
        const path = asString(file?.path);
        const content = asString(file?.content);
        const startLine = asNumber(file?.start_line);
        const lineCount = asNumber(file?.line_count);
        const fileError = getErrorMessage(file);
        return (
          <div key={`${path}:${index}`} className="tc-file-block">
            {path && (
              <MetaRow
                items={[
                  { label: '文件', value: truncate(path, 80) },
                  { label: '行', value: startLine !== null && lineCount !== null ? `${startLine}-${startLine + lineCount - 1}` : '' },
                ]}
              />
            )}
            {fileError && <PreBlock variant="error">{fileError}</PreBlock>}
            {content && <PreBlock variant="output">{content}</PreBlock>}
            {!content && !fileError && <EmptyState text="文件为空" />}
          </div>
        );
      };
      return (
        <>
          {status === 'running' && !result && <EmptyState text="读取中..." />}
          {filesField.length > 0 && filesField.map((file, index) => renderFile(file, index))}
          {singleFile && !filesField.length && renderFile(singleFile, 0)}
        </>
      );
    },
  };
}

function fileDiffSpec(icon: LucideIcon): ToolSpec {
  return {
    icon,
    detail: (args, result, status, toolResultId, conversationId) => {
      const path = asString(args.path) || asString(args.file_path);
      const errorMessage = getErrorMessage(result);
      if (errorMessage) {
        return (
          <>
            {path && <MetaRow items={[{ label: '文件', value: truncate(path, 80) }]} />}
            <PreBlock variant="error">{errorMessage}</PreBlock>
          </>
        );
      }
      if (!toolResultId) {
        const content = asString(result?.content);
        const summary = result ? asString(result.summary) : '';
        const applied = result ? Boolean(result.applied ?? result.success) : null;
        return (
          <>
            {path && <MetaRow items={[{ label: '文件', value: truncate(path, 80) }, { label: '状态', value: applied === true ? '已应用' : applied === false ? '未应用' : '', tone: applied === false ? 'error' : 'default' }]} />}
            {status === 'running' && !result && <EmptyState text="执行中..." />}
            {summary && <PreBlock variant="output">{summary}</PreBlock>}
            {content && <PreBlock variant="output">{content}</PreBlock>}
            {result && !content && !summary && <PreBlock variant="output">{JSON.stringify(result, null, 2)}</PreBlock>}
          </>
        );
      }
      return (
        <FileDiffView
          path={path}
          toolResultId={toolResultId}
          conversationId={conversationId}
          args={args}
        />
      );
    },
  };
}

function fetchUrlSpec(): ToolSpec {
  return {
    icon: Globe,
    detail: (args, result, status) => {
      const url = asString(args.url);
      const errorMessage = getErrorMessage(result);
      if (errorMessage) {
        return (
          <>
            {url && <PreBlock variant="cmd">{url}</PreBlock>}
            <PreBlock variant="error">{errorMessage}</PreBlock>
          </>
        );
      }
      const content = asString(result?.content) || asString(result?.text);
      const title = asString(result?.title);
      const statusCode = asNumber(result?.status_code);
      return (
        <>
          {url && (
            <>
              <CopyButton text={url} label="复制 URL" />
              <PreBlock variant="cmd">{url}</PreBlock>
            </>
          )}
          {status === 'running' && !result && <EmptyState text="抓取中..." />}
          {result && (
            <MetaRow
              items={[
                { label: '状态码', value: statusCode !== null ? String(statusCode) : '' },
                { label: '标题', value: title },
              ]}
            />
          )}
          {content && (
            <>
              <CopyButton text={content} label="复制内容" variant="subtle" />
              <PreBlock variant="output">{content}</PreBlock>
            </>
          )}
        </>
      );
    },
  };
}

function webSearchSpec(): ToolSpec {
  return {
    icon: Search,
    detail: (args, result, status) => {
      const query = asString(args.query);
      const errorMessage = getErrorMessage(result);
      if (errorMessage) {
        return <PreBlock variant="error">{errorMessage}</PreBlock>;
      }
      const results = asArray(result?.results)
        .map((item) => asObject(item))
        .filter((item): item is Record<string, unknown> => item !== null);
      return (
        <>
          {query && <MetaRow items={[{ label: '查询', value: truncate(query, 80), tone: 'muted' }]} />}
          {status === 'running' && !result && <EmptyState text="搜索中..." />}
          {results.length > 0 && (
            <div className="tc-result-list custom-scrollbar">
              {results.map((item, index) => {
                const title = asString(item.title);
                const url = asString(item.url) || asString(item.link);
                const snippet = asString(item.snippet) || asString(item.description);
                return (
                  <div key={`${url}:${index}`} className="tc-result-item">
                    {title && <div className="tc-result-title">{title}</div>}
                    {url && <div className="tc-result-url">{url}</div>}
                    {snippet && <div className="tc-result-snippet">{snippet}</div>}
                  </div>
                );
              })}
            </div>
          )}
          {result && results.length === 0 && !errorMessage && <EmptyState text="无搜索结果" />}
        </>
      );
    },
  };
}

function planModeSpec(): ToolSpec {
  return {
    icon: ClipboardList,
    detail: (args, _result, status) => {
      const permissionMode = asString(args.permission_mode);
      const errorMessage = getErrorMessage(_result);
      if (errorMessage) return <PreBlock variant="error">{errorMessage}</PreBlock>;
      return (
        <>
          <MetaRow items={[{ label: '权限模式', value: permissionMode || 'plan', tone: 'muted' }]} />
          {status === 'running' && <EmptyState text="正在进入计划模式..." />}
          {!errorMessage && status !== 'running' && <EmptyState text="已进入计划模式，仅允许只读与计划类工具" />}
        </>
      );
    },
  };
}

function exitPlanModeSpec(): ToolSpec {
  return {
    icon: ClipboardList,
    detail: (args, result, status) => {
      const plan = asString(args.plan);
      const errorMessage = getErrorMessage(result);
      if (errorMessage) {
        return (
          <>
            {plan && (
              <div className="tc-plan-body">
                <MarkdownContent enableMermaid>{plan}</MarkdownContent>
              </div>
            )}
            <PreBlock variant="error">{errorMessage}</PreBlock>
          </>
        );
      }
      const planId = asString(result?.plan_id);
      const planStatus = asString(result?.status);
      return (
        <>
          {plan && (
            <div className="tc-plan-body">
              <MarkdownContent enableMermaid>{plan}</MarkdownContent>
            </div>
          )}
          {result && (
            <MetaRow
              items={[
                { label: 'plan_id', value: planId, tone: 'muted' },
                { label: '状态', value: planStatus === 'awaiting_approval' ? '等待批准' : planStatus === 'approved' ? '已批准' : planStatus === 'rejected' ? '已拒绝' : planStatus },
              ]}
            />
          )}
          {status === 'running' && !result && <EmptyState text="提交计划中..." />}
        </>
      );
    },
  };
}

const AGENT_STATUS_LABELS: Record<string, string> = {
  queued: '排队中',
  running: '运行中',
  waiting_approval: '等待批准',
  stopping: '停止中',
  completed: '已完成',
  failed: '失败',
  cancelled: '已取消',
  interrupted: '已中断',
  stopped: '已停止',
  missing: '不存在',
};

function agentStatusLabel(run: ToolResult): string {
  if (run?.timed_out === true) return '等待超时';
  const status = asString(run?.status);
  return AGENT_STATUS_LABELS[status] || status;
}

function agentRunBlock(run: ToolResult, index: number): ReactNode {
  const runError = getErrorMessage(run) || asString(run?.error);
  const content = asString(run?.content);
  const runStatus = asString(run?.status);
  return (
    <div key={`${asString(run?.run_id)}:${index}`} className="tc-file-block">
      <MetaRow
        items={[
          { label: 'run_id', value: asString(run?.run_id), tone: 'muted' },
          {
            label: '状态',
            value: agentStatusLabel(run),
            tone: runStatus === 'failed' || runStatus === 'missing' ? 'error' : 'default',
          },
        ]}
      />
      {runError && <PreBlock variant="error">{runError}</PreBlock>}
      {content && <PreBlock variant="output">{content}</PreBlock>}
    </div>
  );
}

function agentSpec(): ToolSpec {
  return {
    icon: Bot,
    detail: (args, result, status) => {
      const errorMessage = getErrorMessage(result);
      const task = asString(args.task);
      const timeout = asNumber(args.timeout_seconds);

      const runs = asArray(result?.runs).map((item) => asObject(item)).filter(Boolean);
      const resultMeta: Array<{ label: string; value: ReactNode; tone?: 'default' | 'error' | 'muted' }> = [];
      if (runs.length === 0) {
        const runIdValue = asString(result?.run_id);
        if (runIdValue) resultMeta.push({ label: 'run_id', value: runIdValue, tone: 'muted' });
        const statusValue = agentStatusLabel(result);
        if (statusValue) resultMeta.push({ label: '状态', value: statusValue });
      }

      return (
        <>
          {task && (
            <>
              <CopyButton text={task} label="复制任务" />
              <PreBlock variant="cmd">{task}</PreBlock>
            </>
          )}
          {timeout !== null && (
            <MetaRow items={[{ label: '等待时间', value: `${timeout} 秒`, tone: 'muted' }]} />
          )}
          {status === 'running' && !result && <EmptyState text="等待子代理返回..." />}
          {errorMessage && <PreBlock variant="error">{errorMessage}</PreBlock>}
          {result && !errorMessage && runs.length > 0 && runs.map(agentRunBlock)}
          {result && !errorMessage && runs.length === 0 && <MetaRow items={resultMeta} />}
        </>
      );
    },
  };
}

function defaultSpec(): ToolSpec {
  return {
    icon: Wrench,
    detail: (args, result, status) => {
      const errorMessage = getErrorMessage(result);
      const argsText = Object.keys(args).length > 0 ? JSON.stringify(args, null, 2) : '';
      const resultText = result ? JSON.stringify(result, null, 2) : '';
      return (
        <>
          {argsText && (
            <>
              <CopyButton text={argsText} label="复制参数" />
              <PreBlock variant="cmd">{argsText}</PreBlock>
            </>
          )}
          {status === 'running' && !result && <EmptyState text="执行中..." />}
          {errorMessage && <PreBlock variant="error">{errorMessage}</PreBlock>}
          {resultText && !errorMessage && (
            <>
              <CopyButton text={resultText} label="复制结果" variant="subtle" />
              <PreBlock variant="output">{resultText}</PreBlock>
            </>
          )}
        </>
      );
    },
  };
}

const FETCH_URL_SPEC = fetchUrlSpec();
const WEB_SEARCH_SPEC = webSearchSpec();

const TOOL_SPECS: Record<string, ToolSpec> = {
  shell: shellSpec(),
  wait_command: shellSpec(),
  grep: grepSpec(),
  glob: globSpec(),
  read: readSpec(),
  edit: fileDiffSpec(Pencil),
  write: fileDiffSpec(Pencil),
  web: {
    icon: Globe,
    detail: (args, result, status) => (
      args.action === 'fetch' || (args.url && !args.query)
        ? FETCH_URL_SPEC
        : WEB_SEARCH_SPEC
    ).detail(args, result, status),
  },
  enter_plan_mode: planModeSpec(),
  exit_plan_mode: exitPlanModeSpec(),
  agent: agentSpec(),
};

function getToolSpec(name: string): ToolSpec {
  return TOOL_SPECS[name] || defaultSpec();
}

export function ToolCallPreview({
  toolName,
  argsText,
  outputText,
}: {
  toolName: string;
  argsText: string;
  outputText?: string | null;
}) {
  const args = asObject(tryParseJSON(argsText)) || {};
  const result = asObject(tryParseJSON(outputText));
  const spec = getToolSpec(toolName);
  return <div className="tc-detail">{spec.detail(args, result, 'done')}</div>;
}

export function ToolCallCard({ item, expanded: controlledExpanded, onExpandedChange }: {
  item: ToolRenderItem; expanded?: boolean; onExpandedChange?: (expanded: boolean) => void;
}) {
  const [localExpanded, setLocalExpanded] = useState(false);
  const expanded = controlledExpanded ?? localExpanded;
  const setExpanded = onExpandedChange ?? setLocalExpanded;
  const [rawOutput, setRawOutput] = useState<string | null>(null);
  const [rawHasMore, setRawHasMore] = useState(false);
  const [rawLoading, setRawLoading] = useState(false);
  const [rawLoadError, setRawLoadError] = useState(false);
  const args = useMemo(() => asObject(tryParseJSON(item.argsText)) || {}, [item.argsText]);
  const storedResult = useMemo(() => asObject(tryParseJSON(item.outputText)), [item.outputText]);
  const hasRawResult = storedResult?.truncated === true && typeof storedResult.preview === 'string';
  const displayOutput = rawOutput ?? item.outputText;
  const result = useMemo(() => asObject(tryParseJSON(displayOutput)), [displayOutput]);
  const spec = getToolSpec(item.name);
  const Icon = spec.icon;
  const statusLabel = item.status === 'done' ? '完成' : item.status === 'error' ? '失败' : '运行中';

  useEffect(() => {
    if (!expanded || !hasRawResult || rawOutput !== null || !item.toolResultId) return;
    let cancelled = false;
    setRawLoading(true);
    setRawLoadError(false);
    messageApi
      .getToolResult(item.conversationId, item.toolResultId)
      .then((slice) => {
        if (cancelled) return;
        setRawOutput(slice.content);
        setRawHasMore(slice.next_offset !== null && slice.next_offset !== undefined);
      })
      .catch(() => {
        if (!cancelled) setRawLoadError(true);
      })
      .finally(() => {
        if (!cancelled) setRawLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [expanded, hasRawResult, item.conversationId, item.toolResultId, rawOutput]);

  return (
    <div className={cn('tool-call', expanded && 'expanded')}>
      <button
        type="button"
        className="tc-header"
        aria-expanded={expanded}
        aria-label={`${item.name} · ${statusLabel}`}
        onClick={() => setExpanded(!expanded)}
      >
        <Icon className="tc-icon" />
        <span className="tc-name">{item.name}</span>
        <span className="tc-summary">{item.summary}</span>
        <span className="tc-status" aria-label={statusLabel}>
          {item.status === 'done' && <Check className="h-3 w-3" style={{ color: 'var(--icon-accent)' }} />}
          {item.status === 'error' && <X className="h-3 w-3" style={{ color: 'var(--destructive, #ef4444)' }} />}
          {item.status === 'running' && <span className="pulsing-dot" />}
        </span>
        <ChevronRight className="tc-chevron" />
      </button>
      {expanded && (
        <div className="tc-body">
          <div className="tc-body-inner">
            {rawLoading && <EmptyState text="加载完整结果中..." />}
            {!rawLoading && rawLoadError && <EmptyState text="加载工具结果失败" />}
            {!rawLoading && !rawLoadError && hasRawResult && rawOutput !== null && !result
              ? <PreBlock variant="output">{rawOutput}</PreBlock>
              : !rawLoading && !rawLoadError
                ? spec.detail(args, result, item.status, item.toolResultId, item.conversationId)
                : null}
            {!rawLoading && !rawLoadError && rawHasMore && (
              <div className="tc-truncated">结果较大，仅显示前 16000 个字符</div>
            )}
          </div>
        </div>
      )}
    </div>
  );
}
