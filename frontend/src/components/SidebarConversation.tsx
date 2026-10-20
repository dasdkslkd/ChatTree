import { startTransition, useCallback, useEffect, useRef, useState } from 'react';
import { RefreshCw } from 'lucide-react';
import { Button } from '@/components/ui/button';
import { TextTooltip } from '@/components/ui/text-tooltip';
import { conversationApi } from '../api/conversation';
import { messageApi } from '../api/message';
import { getApiErrorMessage } from '../api/errors';
import { useRunManager } from '../hooks/useRunManager';
import { streamManager } from '../services/streamManager';
import { transcriptService } from '../services/transcript';
import { createTranscriptRequestCoordinator } from '../services/transcriptRequestCoordinator';
import type { Conversation } from '../types/conversation';
import { setComposerDraft, removeComposerDraft } from '../utils/composerDraft';
import { applyTranscriptPatch, mergeTranscriptPage, type TranscriptState } from '../utils/transcriptItems';
import { TranscriptList } from './transcript/TranscriptList';
import { ChatInput } from './ChatInput';

export function SidebarConversation({ parentConversationId }: { parentConversationId: string }) {
  const [sidebar, setSidebar] = useState<Conversation | null>(null);
  const sidebarRef = useRef<Conversation | null>(null);
  const subscriptionRef = useRef<AbortController | null>(null);
  const [loading, setLoading] = useState(true);
  const [sending, setSending] = useState(false);
  const [refreshCount, setRefreshCount] = useState(0);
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
    let mounted = true;
    const subscription = new AbortController();
    subscriptionRef.current = subscription;
    let flushFrame: number | null = null;
    const unsubscribePatch = streamManager.onTranscriptPatch((patch) => {
      const current = sidebarRef.current;
      if (patch.conversation_id !== current?.id) return;
      // 分页窗口按根到叶排列，节点增量合并需要叶到根。
      const result = applyTranscriptPatch(
        transcriptRef.current, patch,
        new Set(transcriptRef.current.window?.nodeIds.slice().reverse()),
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
  }, [coordinator, parentConversationId, refreshCount]);

  const updateText = useCallback((value: string) => {
    if (sidebarRef.current) setComposerDraft(sidebarRef.current.id, { text: value, editing: null });
  }, []);

  const send = async (content: string, modelId?: string, providerId?: string) => {
    const current = sidebarRef.current;
    if (!current || !content || sending || activeRun) return;
    setSending(true);
    setError(null);
    try {
      // 输入组件在消息获接收后清空；后台订阅继续跟随整个回答。
      await new Promise<void>((resolve, reject) => {
        void streamManager.startStream(current.id, {
          content,
          parent_node_id: current.current_node_id,
          model_id: modelId,
          provider_id: providerId,
          reasoning_effort: current.reasoning_effort ?? undefined,
          thinking_enabled: current.thinking_enabled ?? undefined,
          tool_permission_mode: 'auto_approve',
          task_context_mode: 'detached',
        }, content, current.current_node_id, current.current_node_id, (started) => {
          setComposerDraft(current.id, { text: '', editing: null });
          if (!subscriptionRef.current?.signal.aborted) {
            const next = { ...current, current_node_id: started.target_node_id! };
            sidebarRef.current = next;
            setSidebar(next);
            transcriptRef.current = { ...transcriptRef.current, nodeId: next.current_node_id };
            void coordinator.request({ conversationId: next.id, tipNodeId: next.current_node_id });
          }
          resolve();
        }, subscriptionRef.current!.signal).then((started) => {
          if (!started) reject(new Error(streamManager.getState(current.id)?.errorMessage ?? '发送侧边问题失败'));
        }, reject);
      });
    } finally {
      setSending(false);
    }
  };

  const refresh = async () => {
    const current = sidebarRef.current;
    if (!current || sending) return;
    setSending(true);
    try {
      await conversationApi.delete(current.id);
      streamManager.cleanup(current.id);
      removeComposerDraft(current.id);
      sidebarRef.current = null;
      setSidebar(null);
      transcriptRef.current = { conversationId: null, nodeId: null, revision: 0, runRevisions: {}, items: [] };
      setTranscript(transcriptRef.current);
      setError(null);
      setLoading(true);
      setRefreshCount((count) => count + 1);
    } catch (value) {
      setError(getApiErrorMessage(value, '刷新侧边对话失败'));
    } finally {
      setSending(false);
    }
  };

  return (
    <section className="sidebar-conversation flex min-h-0 flex-1 flex-col" aria-label="侧边对话">
      <TextTooltip content="刷新对话" side="bottom" align="start">
        <Button variant="ghost" size="icon-sm" className="sidebar-conversation-refresh hover:bg-transparent" disabled={!sidebar || sending || loading} onClick={() => void refresh()} aria-label="刷新侧边对话">
          <RefreshCw className="size-3.5" />
        </Button>
      </TextTooltip>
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
      {sidebar && <div className="sidebar-conversation-composer shrink-0">
        <ChatInput
          key={sidebar.id}
          variant="compact"
          conversationId={sidebar.id}
          conversation={sidebar}
          onConversationChange={(next) => {
            if (sidebarRef.current?.id !== next.id) return;
            const updated = {
              ...sidebarRef.current,
              model_id: next.model_id,
              provider_id: next.provider_id,
              reasoning_effort: next.reasoning_effort,
              thinking_enabled: next.thinking_enabled,
            };
            sidebarRef.current = updated;
            setSidebar(updated);
          }}
          disabled={sending}
          isStreaming={Boolean(activeRun)}
          onSend={send}
          onStop={activeRun ? () => void streamManager.stopRun(activeRun.runId) : undefined}
          onValueChange={updateText}
        />
      </div>}
    </section>
  );
}
