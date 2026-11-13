import { memo, useCallback, useEffect, useRef, useState } from 'react';
import { filesApi } from '../api/files';
import { getApiErrorMessage } from '../api/errors';
import { useFileRefresh } from '../hooks/useFileRefresh';
import { useThemeStore } from '../store/themeStore';
import { MarkdownView } from './markdown/MarkdownView';
import { SyntaxHighlighter, oneDark, oneLight } from './markdown/languages';
import { Button } from './ui/button';
import { OfficePreview } from './OfficePreview';
import { toast } from '@/utils/toast';

type ViewerProps = { path: string; name: string; visible: boolean };

export const FileViewer = memo(function FileViewer(props: ViewerProps) {
  const extension = props.name.split('.').pop()?.toLowerCase() ?? '';
  const kind = ['html', 'htm'].includes(extension) ? 'html'
    : extension === 'pdf' ? 'pdf'
    : extension === 'docx' || extension === 'pptx' ? extension
    : ['mp3', 'wav', 'ogg', 'oga', 'opus', 'flac', 'm4a', 'aac'].includes(extension) ? 'audio'
    : ['mp4', 'm4v', 'webm', 'ogv', 'mov'].includes(extension) ? 'video'
    : ['png', 'jpg', 'jpeg', 'gif', 'webp', 'bmp', 'svg', 'ico', 'avif'].includes(extension) ? 'image' : null;
  return kind ? <DocumentPreview {...props} kind={kind} /> : <TextPreview {...props} />;
});

function DocumentPreview({ path, name, visible, kind }: ViewerProps & { kind: 'html' | 'pdf' | 'image' | 'audio' | 'video' | 'docx' | 'pptx' }) {
  const [data, setData] = useState<{ blob: Blob; source: string } | null>(null);
  const [url, setUrl] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [failedPreview, setFailedPreview] = useState<string | null>(null);
  const [showSource, setShowSource] = useState(false);
  const version = useRef<string | undefined>(undefined);
  const mediaRef = useRef<HTMLMediaElement | null>(null);
  const load = useCallback(async (signal: AbortSignal) => {
    try {
      const response = await filesApi.preview(path, version.current, signal);
      const source = kind === 'html' && response.blob ? await response.blob.text() : '';
      if (signal.aborted) return;
      if (response.blob) {
        version.current = response.etag;
        setData({ blob: response.blob, source });
      }
      setError(null);
    } catch (loadError) {
      if (!signal.aborted) setError(getApiErrorMessage(loadError, '加载文件失败'));
    }
  }, [path, kind]);
  useFileRefresh(load, visible);

  useEffect(() => {
    if (!data) return;
    const objectUrl = URL.createObjectURL(data.blob);
    setUrl(objectUrl);
    return () => URL.revokeObjectURL(objectUrl);
  }, [data]);

  useEffect(() => {
    const pauseWhenHidden = () => {
      if (!visible || document.hidden) mediaRef.current?.pause();
    };
    pauseWhenHidden();
    document.addEventListener('visibilitychange', pauseWhenHidden);
    return () => document.removeEventListener('visibilitychange', pauseWhenHidden);
  }, [visible]);

  const Media = kind === 'audio' ? 'audio' : 'video';

  return (
    <div className="flex min-h-0 min-w-0 flex-1 flex-col">
      <div className="flex shrink-0 items-center gap-1 border-b px-2 py-1" style={{ borderColor: 'var(--border)' }}>
        {kind === 'html' && <>
          <Button size="sm" variant={!showSource ? 'secondary' : 'ghost'} aria-pressed={!showSource} onClick={() => setShowSource(false)}>预览</Button>
          <Button size="sm" variant={showSource ? 'secondary' : 'ghost'} aria-pressed={showSource} onClick={() => setShowSource(true)}>源码</Button>
        </>}
        <Button className="ml-auto" size="sm" variant="ghost"
          onClick={() => void filesApi.open(path).catch((openError) => toast.error(getApiErrorMessage(openError, '打开文件失败')))}>
          在系统应用中打开
        </Button>
      </div>
      {error ? <Empty text={error} /> : !url || !data ? <Empty text="加载中..." />
        : kind === 'docx' || kind === 'pptx' ? (
          <OfficePreview blob={data.blob} kind={kind} name={name} visible={visible} />
        ) : kind === 'html' && showSource ? (
          <pre className="min-h-0 flex-1 overflow-auto whitespace-pre-wrap break-words p-3 text-sm">{data.source}</pre>
        ) : kind === 'image' ? (
          failedPreview === url ? <Empty text="图片加载失败，请检查文件格式或在系统应用中打开。" /> :
          <div className="flex min-h-0 flex-1 items-center justify-center overflow-auto p-3">
            <img src={url} alt={name} className="max-h-full max-w-full object-contain" onError={() => setFailedPreview(url)} />
          </div>
        ) : kind === 'audio' || kind === 'video' ? (
          failedPreview === url ? <Empty text="无法播放此文件，当前播放器不支持其编码或文件已损坏。" /> :
          <div className="flex min-h-0 flex-1 items-center justify-center p-3">
            <Media ref={(element) => { mediaRef.current = element; }} src={url} controls preload="metadata"
              aria-label={`${kind === 'audio' ? '音频' : '视频'}预览：${name}`}
              className="max-h-full w-full object-contain" onError={() => setFailedPreview(url)} />
          </div>
        ) : kind === 'html' ? (
          <iframe src={url} aria-label={`网页预览：${name}`} sandbox="allow-scripts" referrerPolicy="no-referrer"
            className="min-h-0 w-full flex-1 border-0 bg-white" />
        ) : (
          <iframe src={url} aria-label={`文档预览：${name}`} className="min-h-0 w-full flex-1 border-0 bg-white" />
        )}
    </div>
  );
}

function extToLanguage(name: string): string | null {
  const dot = name.lastIndexOf('.');
  if (dot < 0) return null;
  const ext = name.slice(dot + 1).toLowerCase();
  const map: Record<string, string> = {
    js: 'javascript', jsx: 'jsx', mjs: 'javascript', cjs: 'javascript',
    ts: 'typescript', tsx: 'tsx', mts: 'typescript',
    py: 'python', rb: 'ruby', rs: 'rust', go: 'go',
    java: 'java', c: 'c', h: 'c', cpp: 'cpp', cc: 'cpp', hpp: 'cpp',
    cs: 'csharp', php: 'php', css: 'css', scss: 'scss', less: 'less',
    html: 'markup', htm: 'markup', xml: 'markup', svg: 'markup',
    json: 'json', jsonc: 'json',
    yaml: 'yaml', yml: 'yaml', toml: 'toml', ini: 'ini', cfg: 'ini',
    sql: 'sql', sh: 'bash', bash: 'bash', zsh: 'bash',
    ps1: 'powershell', pwsh: 'powershell',
    diff: 'diff', patch: 'diff',
  };
  return map[ext] ?? null;
}

const TextPreview = memo(function TextPreview({ path, name, visible }: { path: string; name: string; visible: boolean }) {
  const resolvedTheme = useThemeStore((s) => s.resolvedTheme);
  const [state, setState] = useState<{ loading: boolean; error: string | null; data: { content: string; binary: boolean; truncated: boolean } | null }>({
    loading: true,
    error: null,
    data: null,
  });

  const loadContent = useCallback(async (signal: AbortSignal) => {
    try {
      const data = await filesApi.content(path, signal);
      if (signal.aborted) return;
      setState((current) => (
        !current.loading && !current.error && current.data?.content === data.content
        && current.data.binary === data.binary && current.data.truncated === data.truncated
          ? current
          : { loading: false, error: null, data }
      ));
    } catch (loadError) {
      if (!signal.aborted) setState({ loading: false, error: getApiErrorMessage(loadError, '加载文件失败'), data: null });
    }
  }, [path]);
  useFileRefresh(loadContent, visible);

  if (state.loading) return <Empty text="加载中..." />;
  if (state.error) return <Empty text={state.error} />;
  if (!state.data) return null;

  const { content, binary, truncated } = state.data;
  const isMarkdown = name.toLowerCase().endsWith('.md');
  const language = isMarkdown ? null : extToLanguage(name);
  const lineCount = content.split('\n').length;
  const tooLarge = lineCount > 4000;

  return (
    <div className="min-h-0 w-full max-w-full flex-1 overflow-auto custom-scrollbar">
      {binary ? (
        <Empty text="二进制文件，无法预览。使用「在系统应用中打开」查看完整内容。" />
      ) : truncated ? (
        <Empty text="文件过大，仅预览前 256KB。使用「在系统应用中打开」查看完整内容。" />
      ) : tooLarge && isMarkdown ? (
        <Empty text={`文件行数较多（${lineCount} 行），为保持流畅已关闭预览。使用「在系统应用中打开」查看完整内容。`} />
      ) : tooLarge ? (
        <div>
          <div className="border-b px-3 py-2 text-xs" style={{ borderColor: 'var(--border)', color: 'var(--fg-tertiary)' }}>
            文件行数较多（{lineCount} 行），已显示为纯文本。使用「在系统应用中打开」查看高亮版本。
          </div>
          <pre className="whitespace-pre-wrap break-words px-3 py-2 text-xs" style={{ color: 'var(--fg-85)' }}>{content}</pre>
        </div>
      ) : isMarkdown ? (
        <div className="px-3 py-2 text-sm prose prose-sm max-w-none [&_p]:m-0 [&_p:not(:last-child)]:mb-2">
          <MarkdownView content={content} />
        </div>
      ) : language ? (
        <SyntaxHighlighter
          language={language}
          style={resolvedTheme === 'dark' ? oneDark : oneLight}
          customStyle={{ margin: 0, padding: '10px 12px', background: 'transparent', fontSize: 13, lineHeight: '20px', whiteSpace: 'pre-wrap', wordBreak: 'break-word' }}
          codeTagProps={{ style: { fontFamily: 'var(--font-mono, "JetBrains Mono", ui-monospace, monospace)', display: 'block', width: '100%', whiteSpace: 'pre-wrap', wordBreak: 'break-word' } }}
        >
          {content.replace(/\n$/, '')}
        </SyntaxHighlighter>
      ) : (
        <pre className="whitespace-pre-wrap break-words px-3 py-2 text-sm" style={{ color: 'var(--fg-85)' }}>{content}</pre>
      )}
    </div>
  );
});

function Empty({ text }: { text: string }) {
  return <div className="px-3 py-4 text-xs" style={{ color: 'var(--fg-tertiary)' }}>{text}</div>;
}
