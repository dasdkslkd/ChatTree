import { startTransition, useEffect, useRef, useState, type FormEvent } from 'react';
import { ArrowUp, Loader2, Square } from 'lucide-react';
import { Button } from '@/components/ui/button';
import { Textarea } from '@/components/ui/textarea';
import { conversationApi } from '../api/conversation';
import { messageApi } from '../api/message';
import { getApiErrorMessage } from '../api/errors';
import { useRunManager } from '../hooks/useRunManager';
import { streamManager } from '../services/streamManager';
import { transcriptService } from '../services/transcript';
import { createTranscriptRequestCoordinator } from '../services/transcriptRequestCoordinator';
import { useModelStore } from '../store/modelStore';
import type { Conversation } from '../types/conversation';
import { getComposerDraft, setComposerDraft, removeComposerDraft } from '../utils/composerDraft';
import { applyTranscriptPatch, mergeTranscriptPage, type TranscriptState } from '../utils/transcriptItems';
import { TranscriptList } from './transcript/TranscriptList';

export function SidebarConversation({ parentConversationId }: { parentConversationId: string }) {
  const [sidebar, setSidebar] = useState<Conversation | null>(null);
  const sidebarRef = useRef<Conversation | null>(null);
  const subscriptionRef = useRef<AbortController | null>(null);
  const [text, setText] = useState('');
  const [loading, setLoading] = useState(true);
  const [sending, setSending] = useState(false);
  const [closed, setClosed] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [scrollParent, setScrollParent] = useState<HTMLDivElement | null>(null);
  const [transcript, setTranscript] = useState<TranscriptState>({
    conversationId: null, nodeId: null, revision: 0, runRevisions: {}, items: [],
  });
  const transcriptRef = useRef(transcript);
  const runs = useRunManager(sidebar?.id ?? null);
  const activeRun = runs.find((run) => ['streaming', 'waiting_approval', 'stopping'].includes(run.status));
  const [coordinator] = useState(() => createTranscriptRequestCoordinator({
    fetchSnapshot: transcriptService.fetchBranchSnapshot,
    getVisibleTarget: () => sidebarRef.current ? {
      conversationId: sidebarRef.current.id,
      tipNodeId: sidebarRef.current.current_node_id,
    } : null,
    onLoadingChange: setLoading,
    onErrorChange: (value) => setError(value ? getApiErrorMessage(value, '加载侧边对话失败') : null),
    onSnapshot: (page, older) => {
      const next = mergeTranscriptPage(transcriptRef.current, page, older);
      transcriptRef.current = next;
      setTranscript(next);
    },
  }));

  useEffect(() => {
    if (closed) return;
    let mounted = true;
    const subscription = new AbortController();
    subscriptionRef.current = subscription;
    let flushFrame: number | null = null;
    const unsubscribePatch = streamManager.onTranscriptPatch((patch) => {
      const current = sidebarRef.current;
      if (patch.conversation_id !== current?.id) return;
      const result = applyTranscriptPatch(
        transcriptRef.current, patch,
        new Set(transcriptRef.current.window?.nodeIds),
      );
      if (result.status === 'snapshot_needed') {
        void coordinator.request({ conversationId: current.id, tipNodeId: current.current_node_id });
      } else if (result.status === 'applied') {
        transcriptRef.current = result.state;
        if (flushFrame === null) flushFrame = requestAnimationFrame(() => {
          flushFrame = null;
          startTransition(() => setTranscript(transcriptRef.current));
        });
      }
    });
    const unsubscribeFinish = streamManager.onFinish(({ conversationId }) => {
      const current = sidebarRef.current;
      if (conversationId !== current?.id) return;
      void coordinator.request({ conversationId, tipNodeId: current.current_node_id });
    });
    void (async () => {
      try {
        const current = await conversationApi.openSidebar(parentConversationId);
        if (!mounted) return;
        sidebarRef.current = current;
        setText(getComposerDraft(current.id)?.text ?? '');
        const active = await messageApi.getActiveStreams(current.id);
        if (!mounted) return;
        await streamManager.reconcileRuns(current.id, active);
        if (!mounted) return;
        setSidebar(current);
        await coordinator.request({ conversationId: current.id, tipNodeId: current.current_node_id });
        if (!mounted) return;
        await Promise.all(active.map((run) => streamManager.resumeStream(run.run_id, subscription.signal)));
      } catch (value) {
        if (!mounted) return;
        setError(getApiErrorMessage(value, '打开侧边对话失败'));
        setLoading(false);
      }
    })();
    return () => {
      mounted = false;
      subscription.abort();
      if (flushFrame !== null) cancelAnimationFrame(flushFrame);
      unsubscribePatch();
      unsubscribeFinish();
      coordinator.cancelActive();
    };
  }, [coordinator, parentConversationId, closed]);

  const updateText = (value: string) => {
    setText(value);
    if (sidebarRef.current) setComposerDraft(sidebarRef.current.id, { text: value, editing: null });
  };

  const send = async (event?: FormEvent) => {
    event?.preventDefault();
    const current = sidebarRef.current;
    const content = text.trim();
    if (!current || !content || sending || activeRun) return;
    setSending(true);
    setError(null);
    const model = useModelStore.getState();
    try {
      const started = await streamManager.startStream(current.id, {
        content,
        parent_node_id: current.current_node_id,
        model_id: current.model_id || model.currentModel || undefined,
        provider_id: current.provider_id || model.currentProvider || undefined,
        reasoning_effort: current.reasoning_effort ?? undefined,
        thinking_enabled: current.thinking_enabled ?? undefined,
        tool_permission_mode: 'auto_approve',
        task_context_mode: 'detached',
      }, content, current.current_node_id, current.current_node_id, (started) => {
        setComposerDraft(current.id, { text: '', editing: null });
        if (subscriptionRef.current?.signal.aborted) return;
        const next = { ...current, current_node_id: started.target_node_id! };
        sidebarRef.current = next;
        setSidebar(next);
        updateText('');
        transcriptRef.current = { ...transcriptRef.current, nodeId: next.current_node_id };
        void coordinator.request({ conversationId: next.id, tipNodeId: next.current_node_id });
      }, subscriptionRef.current!.signal);
      if (!started) setError(streamManager.getState(current.id)?.errorMessage ?? '发送侧边问题失败');
    } finally {
      setSending(false);
    }
  };

  const close = async () => {
    const current = sidebarRef.current;
    if (!current || sending) return;
    setSending(true);
    try {
      await conversationApi.delete(current.id);
      streamManager.cleanup(current.id);
      removeComposerDraft(current.id);
      sidebarRef.current = null;
      setSidebar(null);
      setText('');
      transcriptRef.current = { conversationId: null, nodeId: null, revision: 0, runRevisions: {}, items: [] };
      setTranscript(transcriptRef.current);
      setClosed(true);
    } catch (value) {
      setError(getApiErrorMessage(value, '结束侧边对话失败'));
    } finally {
      setSending(false);
    }
  };

  if (closed) return (
    <section className="sidebar-conversation-hint" aria-label="侧边对话">
      <p>侧边对话已结束，历史已清除。</p>
      <Button variant="secondary" size="sm" onClick={() => { setLoading(true); setClosed(false); }}>开始新的侧边对话</Button>
    </section>
  );

  return (
    <section className="sidebar-conversation flex min-h-0 flex-1 flex-col" aria-label="侧边对话">
      <div className="sidebar-conversation-hint shrink-0 text-xs leading-5" style={{ color: 'var(--fg-tertiary)' }}>
        继承主分支最近一轮参考，可读取更早历史、实时进展并转达调整方向。此对话在结束或服务重启后清除。
      </div>
      <div className="sidebar-conversation-actions">
        <span>临时侧边对话</span>
        <Button variant="ghost" size="sm" disabled={!sidebar || sending} onClick={() => void close()} aria-label="结束并清除侧边对话">结束对话</Button>
      </div>
      <div ref={setScrollParent} className="sidebar-conversation-history min-h-0 flex-1 overflow-y-auto custom-scrollbar">
        {transcript.window?.nextCursor && sidebar && (
          <Button variant="ghost" size="sm" className="mb-2 w-full" disabled={loading} onClick={() => {
            void coordinator.request({ conversationId: sidebar.id, tipNodeId: sidebar.current_node_id, beforeNodeId: transcript.window?.nextCursor ?? undefined });
          }}>加载更早消息</Button>
        )}
        <TranscriptList
          items={transcript.items}
          isLoading={loading}
          transcriptError={error}
          scrollParent={scrollParent ?? undefined}
          onCopyItem={async (_item, value) => navigator.clipboard.writeText(value)}
        />
      </div>
      <form className="sidebar-conversation-composer shrink-0" style={{ borderColor: 'var(--border)' }} onSubmit={(event) => void send(event)}>
        <Textarea
          aria-label="向侧边助手提问"
          placeholder="主对话进展如何？也可以要求转达调整方向…"
          className="max-h-40 min-h-20 resize-none text-sm"
          value={text}
          disabled={!sidebar}
          onChange={(event) => updateText(event.target.value)}
          onKeyDown={(event) => {
            if (event.key === 'Enter' && !event.shiftKey && !event.nativeEvent.isComposing) {
              event.preventDefault();
              void send();
            }
          }}
        />
        <div className="flex items-center justify-between gap-2">
          <span className="truncate text-xs" style={{ color: 'var(--fg-tertiary)' }}>
            {sidebar?.model_id || '使用当前主对话模型'}
          </span>
          {activeRun ? (
            <Button type="button" variant="secondary" size="sm" disabled={activeRun.status === 'stopping'} onClick={() => void streamManager.stopRun(activeRun.runId)} aria-label="停止侧边回答">
              <Square className="mr-1 h-3 w-3" />停止
            </Button>
          ) : (
            <Button type="submit" size="sm" disabled={!sidebar || !text.trim() || sending} aria-label="发送侧边问题">
              {sending ? <Loader2 className="h-4 w-4 animate-spin" /> : <ArrowUp className="h-4 w-4" />}
            </Button>
          )}
        </div>
      </form>
    </section>
  );
}
