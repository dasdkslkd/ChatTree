import { useCallback, useEffect, useImperativeHandle, useRef, useState, type Ref } from 'react';
import { Terminal } from '@xterm/xterm';
import { FitAddon } from '@xterm/addon-fit';
import { Eraser, Pencil, Plus, RefreshCw, TerminalSquare, Trash2 } from 'lucide-react';
import '@xterm/xterm/css/xterm.css';
import { Button } from './ui/button';
import { Input } from './ui/input';
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from './ui/select';
import { TextTooltip } from './ui/text-tooltip';
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from './ui/dialog';
import { getApiErrorMessage, ChatTreeApiError } from '../api/errors';
import { terminalsApi, terminalInputQueue, type TerminalSession } from '../api/terminals';
import { connectionScopeRuntime } from '../runtime/connectionScope';
import { useThemeStore } from '../store/themeStore';

function TerminalView({ session, visible, onExit, ref }: {
  session: TerminalSession; visible: boolean; onExit: () => void; ref?: Ref<Pick<Terminal, 'clear'>>;
}) {
  const container = useRef<HTMLDivElement>(null);
  const terminal = useRef<Terminal | null>(null);
  const fit = useRef<FitAddon | null>(null);
  const cursor = useRef(0);
  const writing = useRef(Promise.resolve());
  const replaying = useRef(false);
  const exited = useRef(false);
  const [error, setError] = useState('');
  const [revision, setRevision] = useState(0);
  const resolvedTheme = useThemeStore((state) => state.resolvedTheme);
  useImperativeHandle(ref, () => ({ clear: () => terminal.current?.clear() }), []);

  useEffect(() => {
    const term = new Terminal({
      cols: session.cols, rows: session.rows, cursorBlink: true,
      fontFamily: 'Cascadia Mono, Consolas, Menlo, monospace', fontSize: 13,
      scrollback: 10000, minimumContrastRatio: 4.5,
      allowProposedApi: false,
    });
    const addon = new FitAddon();
    term.loadAddon(addon);
    term.open(container.current!);
    term.textarea?.setAttribute('aria-label', '终端输入');
    terminal.current = term;
    fit.current = addon;
    term.attachCustomKeyEventHandler((event) => {
      if (event.type === 'keydown' && (event.ctrlKey || event.metaKey) && event.shiftKey && event.code === 'KeyC') {
        void navigator.clipboard.writeText(term.getSelection()).catch(() => setError('复制失败，请使用系统复制菜单'));
        return false;
      }
      return true;
    });
    return () => { term.dispose(); terminal.current = null; fit.current = null; };
    // 每个后端会话只创建一个终端渲染实例，尺寸更新不重建屏幕。
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [session.id]);

  useEffect(() => {
    // 终端渲染器需要实际色值；复用应用配色，只更新主题，不重建屏幕或连接。
    const style = getComputedStyle(document.documentElement);
    terminal.current!.options.theme = {
      background: style.getPropertyValue('--bg-surface').trim(),
      foreground: style.getPropertyValue('--foreground').trim(),
      cursor: style.getPropertyValue('--primary').trim(),
      cursorAccent: style.getPropertyValue('--bg-surface').trim(),
      selectionBackground: style.getPropertyValue('--ring').trim(),
      selectionInactiveBackground: style.getPropertyValue('--accent-soft').trim(),
      scrollbarSliderBackground: style.getPropertyValue('--bg-scrollbar').trim(),
      scrollbarSliderHoverBackground: style.getPropertyValue('--border-heavy').trim(),
      scrollbarSliderActiveBackground: style.getPropertyValue('--fg-placeholder').trim(),
    };
  }, [session.id, resolvedTheme]);

  useEffect(() => {
    const term = terminal.current!;
    term.options.disableStdin = false;
    const input = terminalInputQueue((data) => terminalsApi.input(session.id, data), (reason) => {
      term.options.disableStdin = true;
      setError(getApiErrorMessage(reason, '输入发送失败，请重新连接'));
    });
    const subscription = term.onData((data) => {
      // 历史控制序列只恢复屏幕，不能再次向已前进的命令解释器发送设备应答。
      if (!exited.current && !replaying.current) input.push(data);
    });
    return () => { subscription.dispose(); input.close(); };
  }, [session.id, revision]);

  useEffect(() => {
    if (!visible) return;
    const term = terminal.current!;
    const controller = new AbortController();
    let retry: ReturnType<typeof setTimeout> | undefined;
    let stopped = false;
    const connect = async () => {
      try {
        await writing.current;
        if (stopped) return;
        setError('');
        for await (const event of terminalsApi.events(session.id, cursor.current, controller.signal)) {
          if (stopped) return;
          if (event.type === 'output') {
            // 等待解析完成再推进游标；切换回来只接收未显示的输出。
            replaying.current = event.replay;
            writing.current = new Promise<void>((resolve) => term.write(event.data, resolve))
              .then(() => { cursor.current = event.sequence; replaying.current = false; });
            await writing.current;
          } else if (event.type === 'reset') {
            term.reset();
            cursor.current = event.sequence;
          } else if (event.type === 'exit') {
            if (!exited.current) term.writeln(`\r\n[终端已退出，退出码：${event.exit_code ?? '未知'}]`);
            exited.current = true;
            if (event.error) setError(event.error);
            onExit();
          }
        }
      } catch (reason) {
        if (stopped || controller.signal.aborted) return;
        setError(getApiErrorMessage(reason, '连接中断，正在重新连接'));
        if (reason instanceof ChatTreeApiError && reason.status === 404) { onExit(); return; }
        try { connectionScopeRuntime.current(); } catch { return; }
        retry = setTimeout(() => { void connect(); }, 1500);
      }
    };
    void connect();
    term.focus();
    return () => {
      stopped = true;
      clearTimeout(retry);
      controller.abort();
    };
  }, [session.id, visible, revision, onExit]);

  useEffect(() => {
    if (!visible) return;
    let timer: ReturnType<typeof setTimeout>;
    let chain = Promise.resolve();
    const resize = () => {
      clearTimeout(timer);
      timer = setTimeout(() => {
        if (!container.current?.clientWidth || !container.current.clientHeight) return;
        fit.current?.fit();
        const term = terminal.current!;
        if (session.status === 'running') {
          chain = chain.then(() => terminalsApi.resize(session.id, term.cols, term.rows))
            .catch((reason) => setError(getApiErrorMessage(reason, '调整终端尺寸失败')));
        }
      }, 80);
    };
    const observer = new ResizeObserver(resize);
    observer.observe(container.current!);
    resize();
    return () => { clearTimeout(timer); observer.disconnect(); };
  }, [session.id, session.status, visible]);

  return (
    <div className="min-h-0 flex-1 flex-col" style={{ display: visible ? 'flex' : 'none', background: 'var(--bg-surface)' }}>
      {error && <div role="alert" className="flex items-center gap-2 px-3 py-2 text-xs text-destructive">
        <span className="min-w-0 flex-1">{error}</span>
        <button onClick={() => setRevision((value) => value + 1)} aria-label="重新连接终端"><RefreshCw size={14} /></button>
      </div>}
      <div ref={container} className="min-h-0 flex-1 overflow-hidden p-2" />
    </div>
  );
}

export function TerminalPanel({ visible, cwd }: { visible: boolean; cwd?: string }) {
  const activeTerminal = useRef<Pick<Terminal, 'clear'>>(null);
  const [sessions, setSessions] = useState<TerminalSession[]>([]);
  const [selected, setSelected] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [rename, setRename] = useState<TerminalSession | null>(null);
  const [name, setName] = useState('');
  const [closing, setClosing] = useState<TerminalSession | null>(null);
  const refresh = useCallback(() => {
    void terminalsApi.list().then((items) => {
      setSessions(items);
      setSelected((id) => items.some((item) => item.id === id) ? id : items.at(-1)?.id ?? '');
      setError('');
    }).catch((reason) => setError(getApiErrorMessage(reason, '加载终端失败')));
  }, []);
  useEffect(() => {
    if (!visible) return;
    refresh();
    window.addEventListener('focus', refresh);
    return () => window.removeEventListener('focus', refresh);
  }, [visible, refresh]);

  const create = async () => {
    setBusy(true);
    try {
      const session = await terminalsApi.create(cwd);
      setSessions((items) => [...items, session]);
      setSelected(session.id);
      setError('');
    } catch (reason) { setError(getApiErrorMessage(reason, '创建终端失败')); }
    finally { setBusy(false); }
  };
  const active = sessions.find((item) => item.id === selected);
  return (
    <section aria-label="集成终端" className="min-h-0 flex-1 flex-col" style={{ display: visible ? 'flex' : 'none' }}>
      <div className="flex shrink-0 items-center gap-1 border-b px-3 pb-2" style={{ borderColor: 'var(--border)' }}>
        <Select value={selected} onValueChange={setSelected} disabled={!sessions.length}>
          <SelectTrigger size="sm" aria-label="选择终端" className="min-w-0 flex-1 text-xs"><SelectValue placeholder="暂无终端" /></SelectTrigger>
          <SelectContent position="popper" align="start">
            {sessions.map((item, index) => <SelectItem key={item.id} value={item.id}>{index + 1} · {item.name}{item.status === 'exited' ? '（已退出）' : ''}</SelectItem>)}
          </SelectContent>
        </Select>
        <TextTooltip content="新建终端"><Button size="icon" variant="ghost" className="h-8 w-8" aria-label="新建终端" disabled={busy} onClick={() => void create()}><Plus size={16} /></Button></TextTooltip>
        <TextTooltip content="重命名终端"><Button size="icon" variant="ghost" className="h-8 w-8" aria-label="重命名终端" disabled={!active} onClick={() => { setRename(active!); setName(active!.name); }}><Pencil size={14} /></Button></TextTooltip>
        <TextTooltip content="清空终端显示"><Button size="icon" variant="ghost" className="h-8 w-8" aria-label="清空终端显示" disabled={!active} onClick={() => activeTerminal.current?.clear()}><Eraser size={14} /></Button></TextTooltip>
        <TextTooltip content="关闭终端"><Button size="icon" variant="ghost" className="h-8 w-8" aria-label="关闭终端" disabled={!active} onClick={() => setClosing(active!)}><Trash2 size={14} /></Button></TextTooltip>
      </div>
      {error && <div role="alert" className="px-3 py-2 text-xs text-destructive">{error}<button className="ml-2 underline" onClick={refresh}>刷新</button></div>}
      {!sessions.length && <div className="flex flex-1 flex-col items-center justify-center gap-3 px-6 text-center" style={{ color: 'var(--fg-tertiary)' }}>
        <TerminalSquare size={28} strokeWidth={1.5} />
        <p className="text-sm">在项目目录中运行命令</p>
        <p className="text-xs">切换终端或收起侧栏后，进程会继续运行。</p>
        <Button size="sm" variant="secondary" disabled={busy} onClick={() => void create()}>新建终端</Button>
      </div>}
      {sessions.map((session) => <TerminalView key={session.id} ref={selected === session.id ? activeTerminal : undefined} session={session} visible={visible && selected === session.id} onExit={refresh} />)}
      <Dialog open={Boolean(rename)} onOpenChange={(open) => { if (!open) setRename(null); }}>
        <DialogContent><DialogHeader><DialogTitle>重命名终端</DialogTitle></DialogHeader>
          <form onSubmit={(event) => {
            event.preventDefault();
            if (!rename || !name.trim()) return;
            void terminalsApi.rename(rename.id, name.trim()).then((updated) => {
              setSessions((items) => items.map((item) => item.id === updated.id ? updated : item)); setRename(null);
            }).catch((reason) => setError(getApiErrorMessage(reason, '重命名失败')));
          }}>
            <Input autoFocus aria-label="终端名称" maxLength={80} value={name} onChange={(event) => setName(event.target.value)} />
            <DialogFooter className="mt-4"><Button type="submit" disabled={!name.trim()}>保存</Button></DialogFooter>
          </form>
        </DialogContent>
      </Dialog>
      <Dialog open={Boolean(closing)} onOpenChange={(open) => { if (!open) setClosing(null); }}>
        <DialogContent><DialogHeader><DialogTitle>关闭终端？</DialogTitle><DialogDescription>终端及其子进程将被终止，输出记录也会移除。</DialogDescription></DialogHeader>
          <DialogFooter><Button variant="ghost" onClick={() => setClosing(null)}>取消</Button><Button variant="destructive" disabled={busy} onClick={() => {
            if (!closing) return;
            setBusy(true);
            void terminalsApi.close(closing.id).then(() => { setClosing(null); refresh(); })
              .catch((reason) => setError(getApiErrorMessage(reason, '关闭终端失败'))).finally(() => setBusy(false));
          }}>关闭终端</Button></DialogFooter>
        </DialogContent>
      </Dialog>
    </section>
  );
}
