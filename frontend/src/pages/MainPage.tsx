import { executionApi, type ExecutionSnapshot, type ConversationGoal } from '../api/execution';
import { GoalBar } from '../components/GoalBar';
import type { AttachmentReference, BlobReference } from '../types/message';
import {
  useEffect,
  startTransition,
  useState,
  useRef,
  useLayoutEffect,
  useCallback,
  useMemo,
  type DragEvent,
  type KeyboardEvent as ReactKeyboardEvent,
  type PointerEvent as ReactPointerEvent,
} from 'react';
import { cn } from '@/lib/utils';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { Switch } from '@/components/ui/switch';
import { TextTooltip } from '@/components/ui/text-tooltip';
import { CommandOutput } from '../components/CommandOutput';
import { TerminalPanel } from '../components/TerminalPanel';
import { SidebarConversation } from '../components/SidebarConversation';
import { sendToSupervisor } from '../services/supervision';
import {
  Dialog,
  DialogContent,
  DialogHeader,
  DialogTitle,
  DialogDescription,
  DialogFooter,
} from '@/components/ui/dialog';
import {
  DropdownMenu,
  DropdownMenuTrigger,
  DropdownMenuContent,
  DropdownMenuItem,
} from '@/components/ui/dropdown-menu';
import {
  Plus, X, MoreHorizontal, ChevronRight, Square, Bell, ArrowDown,
  Check, Pencil, Loader2, Network, MessageSquare, FileText, Download, FolderOpen, Search, Settings, Trash2,
  PanelLeftClose, PanelLeftOpen, PanelRightClose, PanelRightOpen, ArrowLeft, Folder, TerminalSquare,
} from 'lucide-react';
import { toast } from '@/utils/toast';
import { conversationApi } from '../api/conversation';
import { configApi } from '../api/config';
import { getApiErrorMessage } from '../api/errors';
import { messageApi } from '../api/message';
import { useUiPreferencesStore, type FollowUpMode } from '../store/uiPreferencesStore';
import { runsApi } from '../api/runs';
import { taskNotificationsApi, type TaskNotificationRecord } from '../api/taskNotifications';
import type { TaskStateSnapshot } from '../api/taskState';
import { transcriptService } from '../services/transcript';
import {
  createTranscriptRequestCoordinator,
  type TranscriptRequestCoordinator,
} from '../services/transcriptRequestCoordinator';
import { taskStateCoordinator } from '../services/taskStateCoordinator';
import {
  ConversationSyncCoordinator,
  type ConversationSyncRequest,
  type ConversationSyncResult,
} from '../services/conversationSyncCoordinator';
import type {
  SendMessageRequest,
  ToolPermissionMode,
  TaskContextMode,
} from '../types/message';
import type { ActiveTaskRecord } from '../types/task';
import type { AssistantAnswerItem, PlanApprovalItem, PlanQuestionItem, RunStatusItem, ToolApprovalItem, TranscriptItem, TranscriptPatch, UserMessageItem } from '../types/transcript';
import type { WorkspaceContext } from '../types/conversation';
import { supportsConversationTitles, type ProjectCapabilityConfig } from '../types/model';
import { useConversationStore } from '../store/conversationStore';
import { useModelStore } from '../store/modelStore';
import { useNavigationStore } from '../store/navigationStore';
import { getProfileContext } from '../runtime/profileContext';
import {
  ImportAssetPreviewCache,
} from '../runtime/importAssetPreview';
import {
  COLLAPSED_PROJECT_IDS_STORAGE_KEY,
  LEFT_SIDEBAR_STORAGE_KEY,
  PROJECT_ORDER_STORAGE_KEY,
  RIGHT_PANEL_STORAGE_KEY,
  profileStorageKey,
} from '../runtime/profileStorage';
import { useRunManager } from '../hooks/useRunManager';
import { useRunTranscript } from '../hooks/useRunTranscript';
import { streamManager, type StreamState } from '../services/streamManager';
import { slashRegistry } from '../services/slashRegistry';
import {
  getStoppableRunIdsForSelectedBranch,
  isDetachedRunView,
  isPruneSummaryRun,
  getBranchNodeIds,
  isRunBlockingSelectedBranch,
  isRunVisibleInSelectedTranscript,
  shouldPatchRunIntoMainConversation,
} from '../utils/runVisibility';
import { resolveSendNodeId, resolveSlashStreamNodeId } from '../utils/sendTarget';
import { getSlashRunLabel, shouldQueueForMainThread, shouldRenderRunDraft } from '../utils/slashRuntime';
import {
  groupDetachedSideRuns,
  getWorkflowProgressSteps,
  buildSidePanelDraft,
  getSideRunGroupLabel,
  getSideRunTitle,
  getSideRunStatusText,
  getSideRunStatusColor,
  type SideRunGroupItem,
  type SideRunDraft,
} from '../utils/sideRunGrouping';
import {
  SIDE_RUN_KINDS,
  createQueuedMessageId,
} from '../utils/identifiers';
import {
  createToolPermissionDraft,
  getConfiguredDefaultToolPermissionMode,
  syncToolPermissionDraftFromBranch,
  normalizeToolPermissionMode,
  type ToolPermissionDraft,
} from '../utils/toolPermissionDraft';
import {
  NEW_COMPOSER_DRAFT_KEY,
  getComposerDraft,
  removeComposerDraft,
  setComposerDraft,
} from '../utils/composerDraft';
import {
  getActiveStreamPollingDelay,
  shouldStartActiveStreamPolling,
  getStreamStatusText as getStreamStatusLabel,
} from '../utils/streaming';
import { ChatInput } from '../components/ChatInput';
import { TranscriptList, type TranscriptListHandle, type TranscriptScrollAnchor } from '../components/transcript/TranscriptList';
import TreeView from './TreeView';
import { ConversationLinks, type SidebarTarget } from '../components/ConversationLinks';
import { ConversationFileBrowser } from '../components/FileBrowser';
import { ReviewPanel } from '../components/ReviewPanel';
import {
  getVisibleProjectConversations,
  getWorkspaceForNewConversation,
  groupConversationsByProject,
  encodeProjectId,
  isProjectVisible,
} from '../utils/projectGroups';
import {
  LEFT_SIDEBAR_WIDTH,
  RIGHT_PANEL_WIDTH,
  getKeyboardResizedSidebarWidth,
  getPointerResizedSidebarWidth,
  readStoredSidebarWidth,
  writeStoredSidebarWidth,
  type SidebarResizeSide,
  type SidebarWidthConfig,
} from '../utils/sidebarResize';
import {
  applyTranscriptPatch,
  normalizeTranscriptItems,
  mergeTranscriptPage,
  isTranscriptItemVisibleNow,
  isTranscriptItemOnCurrentBranch,
  getTranscriptItemNodeId,
  getTranscriptItemMessageId,
  getEditableUserMessageAttachmentRefs,
  getUserAttachmentNames,
  type TranscriptState,
  type TranscriptScrollTarget,
} from '../utils/transcriptItems';
import { createTaskPanelItem } from '../utils/activeTask';
import { MarkdownView } from '../components/markdown/MarkdownView';
import {
  getBrowserStorage,
  loadProjectIds,
  saveProjectIds,
} from '../utils/projectStorage';
import {
  normalizeTaskContextMode,
  getBranchToolPermissionMode,
  getBranchTaskContextMode,
} from '../utils/branchMode';
import { formatConversationTime } from '../utils/time';
import { parseFileMention, stripFileMention } from '../utils/fileMention';

const PROFILE_ID = getProfileContext().profileId;
const PROFILE_LEFT_SIDEBAR_STORAGE_KEY = profileStorageKey(PROFILE_ID, LEFT_SIDEBAR_STORAGE_KEY);
const PROFILE_RIGHT_PANEL_STORAGE_KEY = profileStorageKey(PROFILE_ID, RIGHT_PANEL_STORAGE_KEY);
type SidebarResizeSession = {
  side: SidebarResizeSide;
  startClientX: number;
  startWidth: number;
  storageKey: string;
  config: SidebarWidthConfig;
};

function getCurrentVisibleTranscriptTip(): { conversationId: string; tipNodeId: string } | null {
  const state = useConversationStore.getState();
  const conversationId = state.currentConversation?.id;
  const tipNodeId = state.currentNodeId || state.currentConversation?.current_node_id || null;
  return conversationId && tipNodeId ? { conversationId, tipNodeId } : null;
}


function getUserDisplayContent(message: UserMessageItem): string {
  return parseFileMention(message.content)?.cleanContent ?? message.content;
}

type QueuedMessage = {
  id: string;
  conversationId: string;
  nodeId?: string | null;
  anchorNodeId?: string | null;
  blockingRunIds?: string[];
  content: string;
  request: SendMessageRequest;
  error?: string | null;
};

/* ---------- Component ---------- */
const EMPTY_TRANSCRIPT_ITEMS: TranscriptItem[] = [];

export default function ChatPage() {
  const {
    conversations, currentConversation,
    currentNodeId, treeData, pendingScrollNodeId, clearPendingScroll,
    createConversation, selectConversation, deleteConversation, deleteNode, switchNode, loadConversations, loadTree,
    clearCurrentConversation, updateConversationTitle, generateConversationTitle, refreshMessages,
  } = useConversationStore();
  const [isPageVisible, setIsPageVisible] = useState(() => !document.hidden);
  const [sidebarCollapsed, setSidebarCollapsed] = useState(false);
  const [previewRequest, setPreviewRequest] = useState<(SidebarTarget & { conversationId: string }) | null>(null);
  const [outlineCollapsed, setOutlineCollapsed] = useState(false);
  const [rightPanelView, setRightPanelView] = useState<'outline' | 'side' | 'sidebar' | 'tasks' | 'files' | 'review' | 'terminal'>('outline');
  const [selectedSideRunId, setSelectedSideRunId] = useState<string | null>(null);
  const [leftSidebarWidth, setLeftSidebarWidth] = useState(() =>
    readStoredSidebarWidth(getBrowserStorage(), PROFILE_LEFT_SIDEBAR_STORAGE_KEY, LEFT_SIDEBAR_WIDTH),
  );
  const [rightPanelWidth, setRightPanelWidth] = useState(() =>
    readStoredSidebarWidth(getBrowserStorage(), PROFILE_RIGHT_PANEL_STORAGE_KEY, RIGHT_PANEL_WIDTH),
  );
  const [viewportWidth, setViewportWidth] = useState(() => window.innerWidth);
  const activeRightPanelConfig = useMemo(() => ({
    ...RIGHT_PANEL_WIDTH,
    // 中间栏保留 320px，右侧栏使用窗口中剩余的可用宽度。
    maxWidth: Math.max(RIGHT_PANEL_WIDTH.minWidth, Math.min(
      RIGHT_PANEL_WIDTH.maxWidth,
      viewportWidth - (sidebarCollapsed ? 56 : leftSidebarWidth) - 320,
    )),
  }), [viewportWidth, sidebarCollapsed, leftSidebarWidth]);
  const activeRightPanelWidth = Math.min(rightPanelWidth, activeRightPanelConfig.maxWidth);
  const [resizingSidebar, setResizingSidebar] = useState<SidebarResizeSide | null>(null);
  const [scrollPositions, setScrollPositions] = useState<Record<string, TranscriptScrollAnchor | null>>({});
  const [isScrolling, setIsScrolling] = useState(false);
  const [showScrollToBottom, setShowScrollToBottom] = useState(false);
  const [composerHeight, setComposerHeight] = useState(0);
  const [editValue, setEditValue] = useState<string | null>(null);
  const [editTargetNodeId, setEditTargetNodeId] = useState<string | null>(null);
  const [editToolPermissionMode, setEditToolPermissionMode] = useState<ToolPermissionMode | null>(null);
  const [editReturnNodeId, setEditReturnNodeId] = useState<string | null>(null);
  const resetEditState = useCallback(() => {
    setEditValue(null);
    setEditTargetNodeId(null);
    setEditToolPermissionMode(null);
    setEditReturnNodeId(null);
  }, []);
  // 输入框最新文本：由 ChatInput 上报，切换对话/分支时写回草稿
  const composerValueRef = useRef('');
  const handleComposerValueChange = useCallback((value: string) => {
    composerValueRef.current = value;
  }, []);
  const [attachedFiles, setAttachedFiles] = useState<string[]>([]);
  const [attachedImageRefs, setAttachedImageRefs] = useState<Array<{ filename: string; mime_type?: string; blob?: BlobReference }>>([]);
  const attachedFileRefs = useRef<Record<string, AttachmentReference>>({});
  const [queuedMessages, setQueuedMessages] = useState<QueuedMessage[]>([]);
  const [goal, setGoal] = useState<ConversationGoal | null>(null);
  const [goalEditorOpen, setGoalEditorOpen] = useState(false);
  const goalCursorRef = useRef<{ conversationId: string; nodeId: string } | null>(null);
  const activeStreamSyncRef = useRef<() => void>(() => {});
  const [hiddenSideRunIdsByConversation, setHiddenSideRunIdsByConversation] = useState<Record<string, string[]>>({});
  const [taskNotifications, setTaskNotifications] = useState<TaskNotificationRecord[]>([]);
  const [activeTask, setActiveTask] = useState<ActiveTaskRecord | null>(null);
  const [taskContextMode, setTaskContextMode] = useState<TaskContextMode>('attached');
  const selectedBranchTipId = currentNodeId || currentConversation?.current_node_id || null;
  const [renderedTranscript, setRenderedTranscript] = useState<TranscriptState | null>(null);
  const [requestLoading, setRequestLoading] = useState<ReturnType<typeof getCurrentVisibleTranscriptTip>>(null);
  const [requestError, setRequestError] = useState<ReturnType<typeof getCurrentVisibleTranscriptTip>>(null);
  const visibleTranscript = renderedTranscript?.conversationId === currentConversation?.id
    && renderedTranscript?.nodeId === selectedBranchTipId ? renderedTranscript : null;
  const transcriptItems = visibleTranscript?.items ?? EMPTY_TRANSCRIPT_ITEMS;
  const transcriptHasOlder = Boolean(visibleTranscript?.window?.nextCursor);
  const transcriptError = requestError?.conversationId === currentConversation?.id
    && requestError?.tipNodeId === selectedBranchTipId ? '加载对话失败' : null;
  const transcriptLoading = Boolean(selectedBranchTipId && (
    (requestLoading?.conversationId === currentConversation?.id && requestLoading?.tipNodeId === selectedBranchTipId)
    || (!visibleTranscript && !transcriptError)
  ));
  const [planActionPending, setPlanActionPending] = useState<string | null>(null);
  const [planError, setPlanError] = useState<Record<string, string>>({});
  const [toolApprovalPending, setToolApprovalPending] = useState<string | null>(null);
  const [toolApprovalError, setToolApprovalError] = useState<Record<string, string>>({});
  const [, setCopiedTranscriptRunId] = useState<string | null>(null);
  const [toolPermissionDraft, setToolPermissionDraftState] = useState<ToolPermissionDraft>(() => createToolPermissionDraft());
  const [previewImage, setPreviewImage] = useState<{ name: string; url: string } | null>(null);
  const [conversationSearch, setConversationSearch] = useState('');
  const [projectPickerOpen, setProjectPickerOpen] = useState(false);
  const [projectPickerSearch, setProjectPickerSearch] = useState('');
  const [collapsedProjectIds, setCollapsedProjectIds] = useState<Set<string>>(() =>
    new Set(loadProjectIds(COLLAPSED_PROJECT_IDS_STORAGE_KEY)),
  );
  const [expandedHistoryProjectIds, setExpandedHistoryProjectIds] = useState<Set<string>>(() => new Set());
  const [selectedProjectId, setSelectedProjectId] = useState<string | null>(null);
  const modelConfig = useModelStore((state) => state.config);
  const defaultToolPermissionMode = getConfiguredDefaultToolPermissionMode(modelConfig);
  const [projectWorkspaces, setProjectWorkspaces] = useState<WorkspaceContext[]>([]);
  const [projectOrder, setProjectOrder] = useState<string[]>(() => loadProjectIds(PROJECT_ORDER_STORAGE_KEY));
  const [projectConfigs, setProjectConfigs] = useState<Record<string, ProjectCapabilityConfig>>({});
  const [draggingProjectId, setDraggingProjectId] = useState<string | null>(null);
  const [projectFolderSubmitting, setProjectFolderSubmitting] = useState(false);
  const [, refreshImportPreviews] = useState(0);
  const importAssetPreviewCacheRef = useRef<ImportAssetPreviewCache | null>(null);
  if (!importAssetPreviewCacheRef.current) {
    importAssetPreviewCacheRef.current = new ImportAssetPreviewCache(
      conversationApi.fetchAttachmentBlob,
    );
  }
  const importAssetPreviewCache = importAssetPreviewCacheRef.current;
  // 发送前暂存的本地附件：待上传的 File 副本与图片预览对象 URL。
  const pendingImportFilesRef = useRef(new Map<string, File>());
  const pendingImageUrlsRef = useRef(new Map<string, string>());
  const scrollTimeoutRef = useRef<number | null>(null);
  const historyRef = useRef<HTMLDivElement>(null);
  const historyListRef = useRef<TranscriptListHandle>(null);
  const prependAnchorRef = useRef<TranscriptScrollAnchor | null>(null);
  const [historyElement, setHistoryElement] = useState<HTMLDivElement | null>(null);
  const previousScrollTopRef = useRef(0);
  const historyContainerRef = useCallback((element: HTMLDivElement | null) => {
    historyRef.current = element;
    setHistoryElement(element);
  }, []);
  const composerObserverRef = useRef<ResizeObserver | null>(null);
  // 监听底部输入框高度变化，动态调整对话列表底部留白，避免长输入增高后遮挡最后一条消息
  const composerRef = useCallback((node: HTMLElement | null) => {
    composerObserverRef.current?.disconnect();
    composerObserverRef.current = null;
    if (node) {
      const observer = new ResizeObserver((entries) => {
        const entry = entries[0];
        if (entry) setComposerHeight(entry.contentRect.height);
      });
      observer.observe(node);
      composerObserverRef.current = observer;
    }
  }, []);
  const conversationSearchInputRef = useRef<HTMLInputElement>(null);
  const pendingScrollId = useRef<string | null>(null);
  const sidebarResizeRef = useRef<SidebarResizeSession | null>(null);
  const autoScrollRef = useRef(true);
  const steeringMessageIdsRef = useRef(new Set<string>());
  const steerSubmissionRef = useRef<{ key: string; messageId: string } | null>(null);
  const [steeringQueuedMessageId, setSteeringQueuedMessageId] = useState<string | null>(null);
  const toolPermissionDraftRef = useRef<ToolPermissionDraft>(toolPermissionDraft);
  const transcriptRequestCoordinatorRef = useRef<TranscriptRequestCoordinator | null>(null);
  const transcriptStateRef = useRef<TranscriptState>({
    conversationId: null,
    nodeId: null,
    revision: 0,
    runRevisions: {},
    items: [],
  });
  if (!transcriptRequestCoordinatorRef.current) {
    transcriptRequestCoordinatorRef.current = createTranscriptRequestCoordinator({
      fetchSnapshot: transcriptService.fetchBranchSnapshot,
      getVisibleTarget: getCurrentVisibleTranscriptTip,
      onLoadingChange: (loading) => setRequestLoading(loading ? getCurrentVisibleTranscriptTip() : null),
      onSnapshot: (snapshot, older) => {
        if (older) prependAnchorRef.current = historyListRef.current?.getAnchor() ?? null;
        const next = mergeTranscriptPage(transcriptStateRef.current, snapshot, older);
        transcriptStateRef.current = next;
        setRenderedTranscript({ ...next, items: normalizeTranscriptItems(next.items) });
      },
      onErrorChange: (error) => setRequestError(error ? getCurrentVisibleTranscriptTip() : null),
    });
  }

  const loadOlderTranscript = useCallback(async () => {
    const target = getCurrentVisibleTranscriptTip();
    const state = transcriptStateRef.current;
    const beforeNodeId = state.window?.nextCursor;
    if (!target || !beforeNodeId || state.conversationId !== target.conversationId || state.nodeId !== target.tipNodeId) return;
    autoScrollRef.current = false;
    return transcriptRequestCoordinatorRef.current?.request({ ...target, beforeNodeId });
  }, []);

  useLayoutEffect(() => {
    if (prependAnchorRef.current) {
      historyListRef.current?.scrollToAnchor(prependAnchorRef.current);
      prependAnchorRef.current = null;
    }
  }, [transcriptItems]);

  useEffect(
    () => importAssetPreviewCache.subscribe(
      () => refreshImportPreviews((revision) => revision + 1),
    ),
    [importAssetPreviewCache],
  );

  useEffect(() => {
    const handleResize = () => setViewportWidth(window.innerWidth);
    window.addEventListener('resize', handleResize);
    return () => window.removeEventListener('resize', handleResize);
  }, []);

  const beginSidebarResize = useCallback((
    event: ReactPointerEvent<HTMLDivElement>,
    side: SidebarResizeSide,
  ) => {
    if (event.button !== 0) return;

    const session = side === 'left'
      ? {
          side,
          startClientX: event.clientX,
          startWidth: leftSidebarWidth,
          storageKey: PROFILE_LEFT_SIDEBAR_STORAGE_KEY,
          config: LEFT_SIDEBAR_WIDTH,
        }
      : {
          side,
          startClientX: event.clientX,
          startWidth: activeRightPanelWidth,
          storageKey: PROFILE_RIGHT_PANEL_STORAGE_KEY,
          config: activeRightPanelConfig,
        };

    sidebarResizeRef.current = session;
    setResizingSidebar(side);
    event.currentTarget.setPointerCapture?.(event.pointerId);
    event.preventDefault();
  }, [leftSidebarWidth, activeRightPanelWidth, activeRightPanelConfig]);

  const adjustSidebarWidthFromKeyboard = useCallback((
    event: ReactKeyboardEvent<HTMLDivElement>,
    side: SidebarResizeSide,
  ) => {
    if (!['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key)) return;

    event.preventDefault();

    if (side === 'left') {
      const nextWidth = getKeyboardResizedSidebarWidth(side, event.key, leftSidebarWidth, LEFT_SIDEBAR_WIDTH);
      setLeftSidebarWidth(writeStoredSidebarWidth(
        getBrowserStorage(),
        PROFILE_LEFT_SIDEBAR_STORAGE_KEY,
        nextWidth,
        LEFT_SIDEBAR_WIDTH,
      ));
      return;
    }

    const nextWidth = getKeyboardResizedSidebarWidth(side, event.key, activeRightPanelWidth, activeRightPanelConfig);
    setRightPanelWidth(writeStoredSidebarWidth(
      getBrowserStorage(),
      PROFILE_RIGHT_PANEL_STORAGE_KEY,
      nextWidth,
      activeRightPanelConfig,
    ));
  }, [leftSidebarWidth, activeRightPanelWidth, activeRightPanelConfig]);

  useEffect(() => {
    if (!resizingSidebar) return;

    const applyWidth = (session: SidebarResizeSession, width: number) => {
      const storedWidth = writeStoredSidebarWidth(getBrowserStorage(), session.storageKey, width, session.config);
      if (session.side === 'left') {
        setLeftSidebarWidth(storedWidth);
      } else {
        setRightPanelWidth(storedWidth);
      }
    };

    const handlePointerMove = (event: PointerEvent) => {
      const session = sidebarResizeRef.current;
      if (!session) return;

      applyWidth(session, getPointerResizedSidebarWidth(
        session.side,
        session.startWidth,
        session.startClientX,
        event.clientX,
        session.config,
      ));
    };

    const finishResize = () => {
      sidebarResizeRef.current = null;
      setResizingSidebar(null);
    };

    const previousCursor = document.body.style.cursor;
    const previousUserSelect = document.body.style.userSelect;
    document.body.style.cursor = 'col-resize';
    document.body.style.userSelect = 'none';

    window.addEventListener('pointermove', handlePointerMove);
    window.addEventListener('pointerup', finishResize);
    window.addEventListener('pointercancel', finishResize);

    return () => {
      document.body.style.cursor = previousCursor;
      document.body.style.userSelect = previousUserSelect;
      window.removeEventListener('pointermove', handlePointerMove);
      window.removeEventListener('pointerup', finishResize);
      window.removeEventListener('pointercancel', finishResize);
    };
  }, [resizingSidebar]);

  const { activePage, chatViewMode, setChatViewMode, toggleChatViewMode, openSettings } = useNavigationStore();

  const updateToolPermissionDraft = useCallback((draft: ToolPermissionDraft) => {
    toolPermissionDraftRef.current = draft;
    setToolPermissionDraftState(draft);
  }, []);

  const getToolPermissionDraft = useCallback(() => toolPermissionDraftRef.current, []);

  const isAtBottom = useCallback((threshold = 48) => {
    if (!historyRef.current) return true;
    const { scrollTop, scrollHeight, clientHeight } = historyRef.current;
    // 滚底阈值 48px：用户上翻阅读时不被自动滚动打断
    return scrollHeight - scrollTop - clientHeight <= threshold;
  }, []);

  const scrollToBottom = useCallback(() => {
    autoScrollRef.current = true;
    historyListRef.current?.scrollToBottom();
  }, []);

  const handleScroll = useCallback(() => {
    setIsScrolling(true);
    autoScrollRef.current = isAtBottom();
    setShowScrollToBottom(!isAtBottom(160));
    const container = historyRef.current;
    if (container) {
      if (container.scrollTop < previousScrollTopRef.current && container.scrollTop < container.clientHeight) {
        void loadOlderTranscript();
      }
      previousScrollTopRef.current = container.scrollTop;
    }
    if (scrollTimeoutRef.current) clearTimeout(scrollTimeoutRef.current);
    scrollTimeoutRef.current = window.setTimeout(() => setIsScrolling(false), 1000);
  }, [isAtBottom, loadOlderTranscript]);

  // 新对话页（无对话时）跟随全局默认设置变更：默认提供商/模型/思考/推理强度改变后，
  // 立即重新推导，避免停留在旧的默认值。仅当当前仍展示旧的默认值时重算，不覆盖手动改选。
  const prevDefaultRef = useRef<{
    provider: string;
    model: string;
    effort: string | null;
    thinking: boolean | null;
  } | null>(null);
  useEffect(() => {
    if (!modelConfig) return;
    const next = {
      provider: modelConfig.default_provider,
      model: modelConfig.default_model,
      effort: modelConfig.default_reasoning_effort ?? null,
      thinking: modelConfig.default_thinking_enabled ?? null,
    };
    const prev = prevDefaultRef.current;
    prevDefaultRef.current = next;
    const changed = !prev
      || prev.provider !== next.provider
      || prev.model !== next.model
      || prev.effort !== next.effort
      || prev.thinking !== next.thinking;
    if (currentConversation || !prev || !changed) return;
    const ms = useModelStore.getState();
    if (!ms.currentProvider || (ms.currentProvider === prev.provider && ms.currentModel === prev.model)) {
      void ms.resetToDefault();
    }
  }, [modelConfig, currentConversation]);

  useEffect(() => {
    setPreviewImage(null);
    return () => {
      importAssetPreviewCache.clear();
    };
  }, [currentConversation?.id, importAssetPreviewCache]);

  useEffect(() => {
    const conversationId = currentConversation?.id;
    if (!conversationId) return;
    for (const { blob } of attachedImageRefs) {
      if (blob) void importAssetPreviewCache.load(conversationId, blob.blob_id).catch(() => {});
    }
  }, [attachedImageRefs, currentConversation?.id, importAssetPreviewCache]);

  const [renameDialogOpen, setRenameDialogOpen] = useState(false);
  const [renameConversationId, setRenameConversationId] = useState<string | null>(null);
  const [renameTitle, setRenameTitle] = useState('');
  const [projectRenameDialogOpen, setProjectRenameDialogOpen] = useState(false);
  const [projectRenamePath, setProjectRenamePath] = useState<string | null>(null);
  const [projectRenameLabel, setProjectRenameLabel] = useState('');
  const [projectDeletePath, setProjectDeletePath] = useState<string | null>(null);
  const [conversationDeleteTarget, setConversationDeleteTarget] = useState<string | null>(null);
  const [deleteMessageTarget, setDeleteMessageTarget] = useState<UserMessageItem | null>(null);
  const [renameSubmitting, setRenameSubmitting] = useState(false);
  const [projectRenameSubmitting, setProjectRenameSubmitting] = useState(false);

  const handleRenameClick = (id: string, currentTitle: string) => {
    setRenameConversationId(id);
    setRenameTitle(currentTitle || '');
    setRenameDialogOpen(true);
  };

  const handleRenameConfirm = async () => {
    if (renameSubmitting) return;
    setRenameSubmitting(true);
    try {
      if (renameConversationId && renameTitle.trim()) {
        await updateConversationTitle(renameConversationId, renameTitle.trim());
      }
    } catch (error) {
      toast.error(getApiErrorMessage(error, '重命名对话失败'));
      return;
    } finally {
      setRenameSubmitting(false);
    }
    setRenameDialogOpen(false);
    setRenameConversationId(null);
    setRenameTitle('');
  };

  const loadProjects = useCallback(async () => {
    try {
      const data = await configApi.getProjects();
      setProjectConfigs(data.config || {});
      setProjectWorkspaces(data.projects.map((project) => project.workspace));
    } catch (error) {
      toast.error(getApiErrorMessage(error, '加载项目配置失败'));
    }
  }, []);

  useEffect(() => {
    void loadProjects();
  }, [loadProjects]);

  useEffect(() => {
    const reloadProjects = () => {
      void loadProjects();
      void loadConversations();
    };
    window.addEventListener('chattree-projects-updated', reloadProjects);
    return () => window.removeEventListener('chattree-projects-updated', reloadProjects);
  }, [loadConversations, loadProjects]);

  const handleRenameCancel = () => {
    setRenameDialogOpen(false);
    setRenameConversationId(null);
    setRenameTitle('');
  };

  const openProjectRename = (path: string, currentLabel: string) => {
    setProjectRenamePath(path);
    setProjectRenameLabel(currentLabel || '');
    setProjectRenameDialogOpen(true);
  };

  const confirmProjectRename = async () => {
    if (projectRenameSubmitting) return;
    setProjectRenameSubmitting(true);
    try {
      const path = projectRenamePath;
      if (path && projectRenameLabel.trim()) {
        await configApi.updateProject(path, { label: projectRenameLabel.trim() });
        await loadProjects();
        await loadConversations();
      }
      setProjectRenameDialogOpen(false);
      setProjectRenamePath(null);
      setProjectRenameLabel('');
    } catch (error) {
      toast.error(getApiErrorMessage(error, '重命名项目失败'));
    } finally {
      setProjectRenameSubmitting(false);
    }
  };

  const cancelProjectRename = () => {
    setProjectRenameDialogOpen(false);
    setProjectRenamePath(null);
    setProjectRenameLabel('');
  };

  const toggleProjectVisible = async (path: string, visible: boolean) => {
    try {
      await configApi.updateProject(path, { visible });
      await loadProjects();
    } catch (error) {
      toast.error(getApiErrorMessage(error, '更新项目可见性失败'));
    }
  };

  const handleDeleteProjectFromMenu = (path: string) => {
    setProjectDeletePath(path);
  };

  const confirmProjectDelete = async () => {
    const path = projectDeletePath;
    setProjectDeletePath(null);
    if (!path) return;
    try {
      await configApi.deleteProject(path);
      await loadProjects();
      await loadConversations();
      if (selectedProjectId === encodeProjectId(path)) {
        setSelectedProjectId(null);
      }
      toast.success('项目已删除');
    } catch (error) {
      toast.error(getApiErrorMessage(error, '删除项目失败'));
    }
  };

  const confirmConversationDelete = async () => {
    const id = conversationDeleteTarget;
    setConversationDeleteTarget(null);
    if (!id) return;
    try {
      await deleteConversation(id);
    } catch (error) {
      toast.error(getApiErrorMessage(error, '删除对话失败'));
    }
  };

  const activeRunStates = useRunManager(currentConversation?.id ?? null);
  const currentConversationIdRef = useRef<string | null>(null);
  currentConversationIdRef.current = currentConversation?.id ?? null;
  const conversationSubscriptionRef = useRef<{ conversationId: string; controller: AbortController } | null>(null);
  useEffect(() => {
    const conversationId = currentConversation?.id;
    if (!conversationId) return;
    const controller = new AbortController();
    conversationSubscriptionRef.current = { conversationId, controller };
    return () => {
      controller.abort();
      for (const run of streamManager.getConversationStates(conversationId)) {
        if (run.kind === 'chat' && !run.runId.startsWith('client_')) streamManager.detachRun(run.runId);
      }
    };
  }, [currentConversation?.id]);
  const conversationSyncCoordinatorRef = useRef<ConversationSyncCoordinator | null>(null);
  const scheduleConversationSyncRef = useRef<(
    conversationId: string,
    request: ConversationSyncRequest,
  ) => Promise<ConversationSyncResult>>(async () => ({ messagesConfirmed: false }));
  const loadTranscriptSnapshot = useCallback(async (
    conversationId: string | null | undefined,
    tipNodeId?: string | null,
  ) => {
    if (!conversationId || !tipNodeId) {
      transcriptRequestCoordinatorRef.current?.cancelActive();
      transcriptStateRef.current = { conversationId: null, nodeId: null, revision: 0, runRevisions: {}, items: [] };
      setRenderedTranscript(null);
      setRequestError(null);
      setRequestLoading(null);
      return;
    }
    if (document.hidden) return;
    return transcriptRequestCoordinatorRef.current?.request({
      conversationId,
      tipNodeId,
    });
  }, []);
  const refreshVisibleTranscriptSnapshot = useCallback(async (conversationId?: string | null) => {
    const visible = getCurrentVisibleTranscriptTip();
    if (!visible) return;
    if (conversationId && visible.conversationId !== conversationId) return;
    await loadTranscriptSnapshot(visible.conversationId, visible.tipNodeId);
  }, [loadTranscriptSnapshot]);
  const hiddenSideRunIds = useMemo(() => {
    const conversationId = currentConversation?.id;
    return new Set(conversationId ? hiddenSideRunIdsByConversation[conversationId] ?? [] : []);
  }, [currentConversation?.id, hiddenSideRunIdsByConversation]);
  const sidePanelRunStates = useMemo(
    () => activeRunStates.filter((run) => !hiddenSideRunIds.has(run.runId)),
    [activeRunStates, hiddenSideRunIds],
  );
  const hideSideRun = useCallback((conversationId: string, runId: string) => {
    setHiddenSideRunIdsByConversation((current) => {
      const existing = current[conversationId] ?? [];
      if (existing.includes(runId)) return current;
      return {
        ...current,
        [conversationId]: [...existing, runId],
      };
    });
  }, []);
  const applyExecutionSnapshot = useCallback((conversationId: string, state: ExecutionSnapshot) => {
    if (conversationId !== currentConversationIdRef.current) return;
    const selected = useConversationStore.getState();
    const previous = goalCursorRef.current;
    if (state.goal && previous?.nodeId !== state.goal.node_id) activeStreamSyncRef.current();
    if (state.goal && (!previous || previous.conversationId !== conversationId || selected.currentNodeId === previous.nodeId)) {
      selected.setCurrentNodeIdLocal(state.goal.node_id);
    }
    goalCursorRef.current = state.goal ? { conversationId, nodeId: state.goal.node_id } : null;
    setGoal(state.goal);
    setQueuedMessages(state.queued_messages.map((message) => ({
      id: message.id, conversationId, nodeId: message.request.parent_node_id,
      anchorNodeId: message.request.parent_node_id, content: message.request.content,
      blockingRunIds: message.blocking_run_ids, request: message.request, error: message.error,
    })));
  }, []);
  const applyTaskStateSnapshot = useCallback((
    conversationId: string,
    state: TaskStateSnapshot,
  ) => {
    if (conversationId !== currentConversationIdRef.current) return;
    setActiveTask(state.task);
    applyExecutionSnapshot(conversationId, state.execution ?? { goal: null, queued_messages: [] });
  }, [applyExecutionSnapshot]);

  const refreshTaskState = useCallback(async (conversationId: string | null | undefined) => {
    if (!conversationId) {
      setActiveTask(null);
      return null;
    }
    try {
      const state = await taskStateCoordinator.refresh(conversationId);
      applyTaskStateSnapshot(conversationId, state);
      return state;
    } catch (error) {
      console.error('刷新 TaskState 失败:', error);
      return null;
    }
  }, [applyTaskStateSnapshot]);

  useEffect(() => {
    const conversationId = currentConversation?.id;
    setActiveTask(null);
    setGoal(null);
    setQueuedMessages([]);
    setGoalEditorOpen(false);
    if (!conversationId) return;
    const unsubscribe = taskStateCoordinator.subscribe(conversationId, (state) => {
      applyTaskStateSnapshot(conversationId, state);
    });
    void taskStateCoordinator.refresh(conversationId).catch((error) => {
      console.error('刷新 TaskState 失败:', error);
    });
    return unsubscribe;
  }, [applyTaskStateSnapshot, currentConversation?.id]);
  useEffect(() => {
    void slashRegistry.refresh().catch(() => {});
  }, []);
  const startStreaming = useCallback(
    async (
      convId: string,
      request: SendMessageRequest,
      pending: string | null = null,
      requestNodeId?: string,
      anchorNodeId?: string | null,
    ) => {
      const requestedAnchorNodeId = anchorNodeId ?? requestNodeId ?? request.parent_node_id ?? null;
      await streamManager.startStream(convId, request, pending, requestNodeId, anchorNodeId, (started) => {
        const startedAnchorNodeId = started.anchor_node_id;
        const visible = getCurrentVisibleTranscriptTip();
        // 只在创建确认时跟随新锚点；已有节点更新和运行终态都不改变选择。
        if (
          request.focus_new_node !== false
          && startedAnchorNodeId
          && startedAnchorNodeId !== started.target_node_id
          && startedAnchorNodeId !== requestedAnchorNodeId
          && visible?.conversationId === convId
          && visible.tipNodeId === requestedAnchorNodeId
        ) {
          useConversationStore.getState().setCurrentNodeIdLocal(startedAnchorNodeId);
          if (!document.hidden) {
            void scheduleConversationSyncRef.current(convId, {
              reason: 'run-started-anchor', include: ['tree'],
            });
          }
        }
      }, conversationSubscriptionRef.current?.conversationId === convId
        ? conversationSubscriptionRef.current.controller.signal
        : AbortSignal.abort());
    },
    [],
  );
  const [localStreamingConversationCounts, setLocalStreamingConversationCounts] = useState<Map<string, number>>(() => new Map());
  const [backendActiveStreamConversationCounts, setBackendActiveStreamConversationCounts] = useState<Map<string, number>>(() => new Map());
  const activeStreamConversationCounts = useMemo(() => {
    const counts = new Map<string, number>();
    for (const [id, count] of localStreamingConversationCounts) counts.set(id, Math.max(counts.get(id) ?? 0, count));
    for (const [id, count] of backendActiveStreamConversationCounts) counts.set(id, Math.max(counts.get(id) ?? 0, count));
    return counts;
  }, [localStreamingConversationCounts, backendActiveStreamConversationCounts]);
  const projectDragMovedRef = useRef(false);
  const projectGroupRefs = useRef(new Map<string, HTMLDivElement>());
  const projectFlipFirstRef = useRef<Map<string, number> | null>(null);

  const refreshTaskNotifications = useCallback(async (conversationId: string | null | undefined) => {
    if (!conversationId) {
      setTaskNotifications([]);
      return;
    }
    try {
      const notifications = (await taskNotificationsApi.list(conversationId)).notifications;
      const knownRunIds = new Set(streamManager.getConversationStates(conversationId).map((run) => run.runId));
      const sourceRunIds = [...new Set(notifications
        .filter((item) => item.status !== 'delivery_cancelled' && item.source_run_kind !== 'command')
        .map((item) => String(item.source_run_id)))]
        .filter((runId) => !knownRunIds.has(runId));
      const runs = await Promise.all(sourceRunIds.map((runId) => runsApi.get(runId)));
      runs.forEach((run) => streamManager.trackRun(run));
      setTaskNotifications(notifications);
    } catch (error) {
      console.error('刷新 task notification 失败:', error);
    }
  }, []);
  useEffect(() => {
    void refreshTaskNotifications(currentConversation?.id);
  }, [currentConversation?.id, refreshTaskNotifications]);
  const handleBindTaskNotification = useCallback(async (notificationId: string) => {
    const conversationId = currentConversation?.id;
    const deliveryNodeId = selectedBranchTipId || currentConversation?.current_node_id || null;
    if (!conversationId || !deliveryNodeId) return;
    try {
      const { notification } = await taskNotificationsApi.bind(conversationId, notificationId, deliveryNodeId);
      if (typeof notification.delivery_run_id === 'string') {
        const run = await runsApi.get(notification.delivery_run_id);
        streamManager.trackRun(run);
        void streamManager.resumeStream(run.run_id,
          conversationSubscriptionRef.current?.conversationId === conversationId
            ? conversationSubscriptionRef.current.controller.signal
            : AbortSignal.abort(),
        ).catch((error) => {
          toast.error(getApiErrorMessage(error, '接收通知回复失败'));
        });
        const visible = getCurrentVisibleTranscriptTip();
        if (run.target_node_id && visible?.conversationId === conversationId && visible.tipNodeId === deliveryNodeId) {
          useConversationStore.getState().setCurrentNodeIdLocal(run.target_node_id);
          void scheduleConversationSyncRef.current(conversationId, { reason: 'notification-bound', include: ['tree'] });
        }
      }
      await refreshTaskNotifications(conversationId);
      void refreshVisibleTranscriptSnapshot(conversationId);
    } catch (error) {
      toast.error(getApiErrorMessage(error, '绑定通知失败'));
    }
  }, [currentConversation?.current_node_id, currentConversation?.id, refreshTaskNotifications, refreshVisibleTranscriptSnapshot, selectedBranchTipId]);
  const handleDeleteTaskNotification = useCallback(async (notificationId: string) => {
    const conversationId = currentConversation?.id;
    if (!conversationId) return;
    try {
      await taskNotificationsApi.delete(conversationId, notificationId);
      await refreshTaskNotifications(conversationId);
      void refreshVisibleTranscriptSnapshot(conversationId);
    } catch (error) {
      toast.error(getApiErrorMessage(error, '删除通知失败'));
    }
  }, [currentConversation?.id, refreshTaskNotifications, refreshVisibleTranscriptSnapshot]);
  const taskNotificationsByRunId = useMemo(() => {
    const byRunId = new Map<string, TaskNotificationRecord[]>();
    for (const notification of taskNotifications) {
      if (notification.status === 'delivery_cancelled' || notification.source_run_kind === 'command') continue;
      const runId = String(notification.source_run_id);
      const entries = byRunId.get(runId) ?? [];
      entries.push(notification);
      byRunId.set(runId, entries);
    }
    return byRunId;
  }, [taskNotifications]);
  const currentBranchNodeIds = useMemo(() => {
    return getBranchNodeIds(treeData?.nodes ?? [], selectedBranchTipId);
  }, [treeData, selectedBranchTipId]);
  const currentBranchToolPermissionMode = useMemo(
    () => getBranchToolPermissionMode(transcriptItems, selectedBranchTipId),
    [transcriptItems, selectedBranchTipId],
  );
  const liveBranchToolPermissionMode = useMemo(() => {
    const runs = activeRunStates
      .filter((run) => isRunVisibleInSelectedTranscript(run, selectedBranchTipId, currentBranchNodeIds))
      .filter((run) => normalizeToolPermissionMode(run.toolPermissionMode))
      .sort((a, b) => b.createdAt - a.createdAt);
    return normalizeToolPermissionMode(runs[0]?.toolPermissionMode);
  }, [activeRunStates, currentBranchNodeIds, selectedBranchTipId]);
  const retryToolPermissionModeRef = useRef<ToolPermissionMode | null>(null);
  retryToolPermissionModeRef.current = liveBranchToolPermissionMode ?? currentBranchToolPermissionMode ?? null;
  const currentBranchTaskContextMode = useMemo(
    () => getBranchTaskContextMode(transcriptItems, selectedBranchTipId),
    [transcriptItems, selectedBranchTipId],
  );
  const liveBranchTaskContextMode = useMemo(() => {
    const runs = activeRunStates
      .filter((run) => isRunVisibleInSelectedTranscript(run, selectedBranchTipId, currentBranchNodeIds))
      .filter((run) => normalizeTaskContextMode(run.taskContextMode))
      .sort((a, b) => b.createdAt - a.createdAt);
    return normalizeTaskContextMode(runs[0]?.taskContextMode);
  }, [activeRunStates, currentBranchNodeIds, selectedBranchTipId]);
  useEffect(() => {
    const inherited = liveBranchToolPermissionMode ?? currentBranchToolPermissionMode;
    const next = currentConversation?.supervised ? createToolPermissionDraft('supervised') : syncToolPermissionDraftFromBranch(
      currentConversation && toolPermissionDraftRef.current.mode === 'supervised'
        ? createToolPermissionDraft(inherited ?? defaultToolPermissionMode) : toolPermissionDraftRef.current,
      inherited,
    );
    if (next !== toolPermissionDraftRef.current) {
      updateToolPermissionDraft(next);
    }
  }, [currentConversation, defaultToolPermissionMode, currentBranchToolPermissionMode, liveBranchToolPermissionMode, updateToolPermissionDraft]);

  useEffect(() => {
    if (!currentConversation?.supervised) return;
    setRightPanelView('sidebar');
    setChatViewMode('chat');
  }, [currentConversation?.id, currentConversation?.supervised, setChatViewMode]);

  useEffect(() => {
    setTaskContextMode(liveBranchTaskContextMode ?? currentBranchTaskContextMode ?? 'attached');
  }, [currentBranchTaskContextMode, liveBranchTaskContextMode, currentConversation?.id]);

  useEffect(() => {
    if (currentConversation || toolPermissionDraftRef.current.explicit) return;
    const current = toolPermissionDraftRef.current;
    if (current.mode !== defaultToolPermissionMode) {
      updateToolPermissionDraft(createToolPermissionDraft(defaultToolPermissionMode));
    }
  }, [currentConversation, defaultToolPermissionMode, updateToolPermissionDraft]);

  const sideRunDrafts = useMemo(() => sidePanelRunStates
    .filter((run) => shouldRenderRunDraft(run) || taskNotificationsByRunId.has(run.runId))
    .map((run) => {
      if (!isDetachedRunView(run, selectedBranchTipId, currentBranchNodeIds)
        && !taskNotificationsByRunId.has(run.runId)) return null;
      return buildSidePanelDraft(run);
    })
    .filter((draft): draft is SideRunDraft => Boolean(draft))
    .filter((draft) => draft.showPendingBubble || draft.showStreamBlock),
    [currentBranchNodeIds, selectedBranchTipId, sidePanelRunStates, taskNotificationsByRunId],
  );

  const sideRunGroups = useMemo(
    () => groupDetachedSideRuns(sideRunDrafts),
    [sideRunDrafts],
  );
  const sideRunTopLevelCount = useMemo(
    () => sideRunGroups.reduce((total, group) => total + group.runs.length, 0),
    [sideRunGroups],
  );
  const selectedSideRunItem = useMemo((): SideRunGroupItem<SideRunDraft> | null => {
    if (!selectedSideRunId) return null;
    for (const group of sideRunGroups) {
      for (const item of group.runs) {
        if (item.run.runId === selectedSideRunId) return item;
        const step = item.steps.find((candidate) => candidate.run.runId === selectedSideRunId);
        if (step) {
          return {
            draft: step,
            run: step.run,
            steps: [],
          };
        }
      }
    }
    const selectedRun = sidePanelRunStates.find((run) => run.runId === selectedSideRunId)
      || activeRunStates.find((run) => run.runId === selectedSideRunId);
    if (selectedRun && SIDE_RUN_KINDS.has(selectedRun.kind) && shouldRenderRunDraft(selectedRun)) {
      const draft = buildSidePanelDraft(selectedRun);
      const steps = activeRunStates
        .filter((run) => run.createdByRunId === selectedRun.runId)
        .filter((run) => SIDE_RUN_KINDS.has(run.kind))
        .filter((run) => shouldRenderRunDraft(run))
        .map(buildSidePanelDraft)
        .sort((a, b) => (a.run.createdAt || 0) - (b.run.createdAt || 0));
      return {
        draft,
        run: selectedRun,
        steps,
      };
    }
    return null;
  }, [activeRunStates, selectedSideRunId, sidePanelRunStates, sideRunGroups]);
  const selectedSubagentRunId = selectedSideRunItem?.run.kind === 'subagent'
    ? selectedSideRunItem.run.runId
    : null;
  const selectedRunTranscript = useRunTranscript(isPageVisible ? selectedSubagentRunId : null);

  const currentBranchStreamingRunIds = useMemo(
    () => activeRunStates
      .filter((run) => isRunBlockingSelectedBranch(run, selectedBranchTipId, currentBranchNodeIds))
      .map((run) => run.runId),
    [activeRunStates, currentBranchNodeIds, selectedBranchTipId],
  );
  const currentBranchStoppableRunIds = useMemo(
    () => getStoppableRunIdsForSelectedBranch(activeRunStates, selectedBranchTipId, currentBranchNodeIds),
    [activeRunStates, currentBranchNodeIds, selectedBranchTipId],
  );
  const currentBranchHasStreamingChat = currentBranchStreamingRunIds.length > 0;
  const currentSteerRunId = activeRunStates.find((run) =>
    run.kind === 'chat' && currentBranchStreamingRunIds.includes(run.runId)
  )?.runId;
  const handleToolPermissionModeChange = useCallback(async (mode: ToolPermissionMode) => {
    if (!currentSteerRunId) {
      updateToolPermissionDraft({ mode, explicit: true });
      return;
    }
    try {
      const run = await runsApi.updatePermissionMode(currentSteerRunId, mode);
      streamManager.trackRun(run);
      if (currentConversationIdRef.current === run.conversation_id) {
        updateToolPermissionDraft(createToolPermissionDraft(mode));
      }
    } catch (error) {
      toast.error(getApiErrorMessage(error, '修改运行权限失败'));
    }
  }, [currentSteerRunId, updateToolPermissionDraft]);
  const taskPanelItem = useMemo(() => createTaskPanelItem(activeTask), [activeTask]);
  const taskPanelOpenCount = taskPanelItem ? 1 : 0;
  const pendingUserItems = useMemo(() => {
    if (!currentConversation) return [];
    const landedNodeIds = new Set(
      transcriptItems
        .filter((item): item is UserMessageItem => item.type === 'user_message')
        .map((item) => item.node_id),
    );
    return activeRunStates
      .filter((run) =>
        run.conversationId === currentConversation.id
        && run.pendingUserMessage
        && (run.status === 'streaming' || run.status === 'waiting_approval' || run.status === 'stopping')
        && shouldPatchRunIntoMainConversation(run)
        && isRunVisibleInSelectedTranscript(run, selectedBranchTipId, currentBranchNodeIds)
        && (!run.nodeId || !landedNodeIds.has(run.nodeId)),
      )
      .map((run) => ({
        id: `pending:${run.runId}`,
        runId: run.runId,
        content: run.pendingUserMessage as string,
      }));
  }, [
    activeRunStates,
    currentBranchNodeIds,
    currentConversation,
    selectedBranchTipId,
    transcriptItems,
  ]);

  useEffect(() => {
    const conversationId = currentConversation?.id;
    if (!conversationId || !selectedBranchTipId) {
      void loadTranscriptSnapshot(conversationId, selectedBranchTipId);
      return;
    }
    const transcriptState = transcriptStateRef.current;
    if (
      transcriptState.conversationId === conversationId
      && transcriptState.nodeId === selectedBranchTipId
    ) {
      return;
    }
    void loadTranscriptSnapshot(conversationId, selectedBranchTipId);
  }, [currentConversation?.id, loadTranscriptSnapshot, selectedBranchTipId]);

  useEffect(
    () => () => transcriptRequestCoordinatorRef.current?.cancelActive(),
    [],
  );

  useEffect(() => {
    if (selectedSideRunId && !selectedSideRunItem) {
      setSelectedSideRunId(null);
    }
  }, [selectedSideRunId, selectedSideRunItem]);

  useEffect(() => {
    const conversationId = currentConversation?.id;
    const runId = selectedSideRunId;
    if (!isPageVisible || !conversationId || !runId) return;
    const subscription = new AbortController();
    const run = streamManager.getConversationStates(conversationId)
      .find((candidate) => candidate.runId === runId);
    if (
      run
      && SIDE_RUN_KINDS.has(run.kind)
      && run.kind !== 'subagent'
    ) {
      void streamManager.resumeStream(run.runId, subscription.signal).catch(() => {});
    }
    return () => {
      subscription.abort();
    };
  }, [currentConversation?.id, isPageVisible, selectedSideRunId]);

  const visibleQueuedMessages = useMemo(
    () => queuedMessages
      .filter((message) =>
        message.conversationId === currentConversation?.id
        && (!message.nodeId || message.nodeId === selectedBranchTipId || message.blockingRunIds?.includes(currentSteerRunId ?? ''))
      )
      .map(({ id, content, error }) => ({ id, content, error, canSteer: Boolean(currentSteerRunId) && !slashRegistry.match(content) })),
    [queuedMessages, currentConversation?.id, selectedBranchTipId, currentSteerRunId],
  );
  const projectVisibility = useMemo(
    () => Object.fromEntries(
      Object.entries(projectConfigs).map(([path, project]) => [path, project.visible !== false]),
    ),
    [projectConfigs],
  );
  const defaultWorkspace = useMemo(
    () => conversations.find((conversation) =>
      conversation.workspace?.cwd && isProjectVisible(conversation.workspace.cwd, projectVisibility)
    )?.workspace || null,
    [conversations, projectVisibility],
  );
  const projectGroups = useMemo(
    () => groupConversationsByProject(conversations, {
      defaultWorkspace,
      extraWorkspaces: projectWorkspaces,
      collapsedProjectIds,
      expandedHistoryProjectIds,
      searchQuery: conversationSearch,
      projectOrder,
      projectVisibility,
    }),
    [conversations, defaultWorkspace, projectWorkspaces, collapsedProjectIds, expandedHistoryProjectIds, conversationSearch, projectOrder, projectVisibility],
  );
  const allProjectGroups = useMemo(
    () => groupConversationsByProject(conversations, {
      defaultWorkspace,
      extraWorkspaces: projectWorkspaces,
      collapsedProjectIds,
      expandedHistoryProjectIds,
      projectOrder,
      projectVisibility,
    }),
    [conversations, defaultWorkspace, projectWorkspaces, collapsedProjectIds, expandedHistoryProjectIds, projectOrder, projectVisibility],
  );
  const measureProjectGroupTops = useCallback((skipProjectId?: string) => {
    const tops = new Map<string, number>();
    for (const [projectId, element] of projectGroupRefs.current.entries()) {
      if (projectId === skipProjectId) continue;
      element.getAnimations().forEach((animation) => animation.cancel());
      tops.set(projectId, element.getBoundingClientRect().top);
    }
    return tops;
  }, []);

  useLayoutEffect(() => {
    const first = projectFlipFirstRef.current;
    if (!first) return;
    projectFlipFirstRef.current = null;

    window.requestAnimationFrame(() => {
      for (const group of projectGroups) {
        if (group.id === draggingProjectId) continue;
        const element = projectGroupRefs.current.get(group.id);
        const previousTop = first.get(group.id);
        if (!element || previousTop == null) continue;
        const delta = previousTop - element.getBoundingClientRect().top;
        if (!delta) continue;
        element.animate(
          [
            { transform: `translateY(${delta}px)` },
            { transform: 'translateY(0)' },
          ],
          { duration: 240, easing: 'cubic-bezier(.22,1,.36,1)' },
        );
      }
    });
  }, [draggingProjectId, projectGroups]);

  const selectedNewConversationWorkspace = useMemo(
    () => getWorkspaceForNewConversation(allProjectGroups, selectedProjectId, defaultWorkspace),
    [allProjectGroups, selectedProjectId, defaultWorkspace],
  );

  const fileBrowserWorkspace = currentConversation?.workspace
    || selectedNewConversationWorkspace
    || defaultWorkspace
    || null;
  const fileBrowserRootsKey = JSON.stringify(fileBrowserWorkspace?.workspace_roots?.length
    ? fileBrowserWorkspace.workspace_roots
    : (fileBrowserWorkspace?.cwd ? [fileBrowserWorkspace.cwd] : []));
  const fileBrowserRoots = useMemo(
    () => [...new Set((JSON.parse(fileBrowserRootsKey) as string[]).filter(Boolean))],
    [fileBrowserRootsKey],
  );

  useEffect(() => {
    if (!allProjectGroups.length) return;
    if (!selectedProjectId || !allProjectGroups.some((group) => group.id === selectedProjectId)) {
      setSelectedProjectId(allProjectGroups[0].id);
    }
  }, [allProjectGroups, selectedProjectId]);

  useEffect(() => {
    if (!currentConversation?.workspace?.cwd) return;
    const group = allProjectGroups.find((item) => item.path === currentConversation.workspace?.cwd);
    if (group && group.id !== selectedProjectId) {
      setSelectedProjectId(group.id);
    }
  }, [currentConversation?.workspace?.cwd, allProjectGroups, selectedProjectId]);

  useEffect(() => {
    saveProjectIds(COLLAPSED_PROJECT_IDS_STORAGE_KEY, Array.from(collapsedProjectIds));
  }, [collapsedProjectIds]);

  const toggleProjectCollapsed = (projectId: string) => {
    setCollapsedProjectIds((prev) => {
      const next = new Set(prev);
      if (next.has(projectId)) next.delete(projectId);
      else next.add(projectId);
      return next;
    });
  };

  const updateProjectOrder = useCallback((order: string[]) => {
    setProjectOrder(order);
    saveProjectIds(PROJECT_ORDER_STORAGE_KEY, order);
  }, []);

  const handleProjectDragStart = useCallback((event: DragEvent, projectId: string) => {
    projectDragMovedRef.current = false;
    setDraggingProjectId(projectId);
    event.dataTransfer.effectAllowed = 'move';
    event.dataTransfer.setData('text/plain', projectId);
  }, []);

  const handleProjectDragOver = useCallback((event: DragEvent, targetProjectId: string) => {
    if (!draggingProjectId || draggingProjectId === targetProjectId) return;
    event.preventDefault();
    event.dataTransfer.dropEffect = 'move';

    const ids = allProjectGroups.map((group) => group.id);
    const fromIndex = ids.indexOf(draggingProjectId);
    const targetIndex = ids.indexOf(targetProjectId);
    if (fromIndex < 0 || targetIndex < 0) return;

    const rect = event.currentTarget.getBoundingClientRect();
    const insertAfterTarget = event.clientY > rect.top + rect.height / 2;
    const withoutDragged = ids.filter((id) => id !== draggingProjectId);
    const targetIndexAfterRemoval = withoutDragged.indexOf(targetProjectId);
    const insertIndex = targetIndexAfterRemoval + (insertAfterTarget ? 1 : 0);
    withoutDragged.splice(insertIndex, 0, draggingProjectId);

    if (withoutDragged.join('\u0000') !== ids.join('\u0000')) {
      projectDragMovedRef.current = true;
      projectFlipFirstRef.current = measureProjectGroupTops(draggingProjectId);
      updateProjectOrder(withoutDragged);
    }
  }, [allProjectGroups, draggingProjectId, measureProjectGroupTops, updateProjectOrder]);

  const handleProjectDragEnd = useCallback(() => {
    setDraggingProjectId(null);
    window.setTimeout(() => {
      projectDragMovedRef.current = false;
    }, 100);
  }, []);

  const toggleHistoryExpanded = (projectId: string) => {
    setExpandedHistoryProjectIds((prev) => {
      const next = new Set(prev);
      if (next.has(projectId)) next.delete(projectId);
      else next.add(projectId);
      return next;
    });
  };

  const workspaceForCreateRequest = () => (
    selectedNewConversationWorkspace.cwd ? selectedNewConversationWorkspace : undefined
  );

  const handleAddProjectFolder = async () => {
    setProjectPickerOpen(false);
    if (!window.electronAPI) {
      toast.error('请在桌面客户端中添加项目文件夹');
      return;
    }
    setProjectFolderSubmitting(true);
    try {
      const path = await window.electronAPI.selectProjectFolder();
      if (!path) return;
      const workspace = await conversationApi.resolveProjectFolder(path);
      await loadProjects();
      setSelectedProjectId(workspace.project_id || encodeProjectId(workspace.cwd));
      setProjectPickerSearch('');
    } catch (error) {
      toast.error(getApiErrorMessage(error, '项目文件夹处理失败'));
    } finally {
      setProjectFolderSubmitting(false);
    }
  };

  /** 把选中的目录加入当前项目 roots。 */
  const handleAppendProjectFolder = async () => {
    setProjectPickerOpen(false);
    if (!window.electronAPI) {
      toast.error('请在桌面客户端中添加项目文件夹');
      return;
    }
    const base = selectedNewConversationWorkspace;
    const cwd = base?.cwd;
    if (!cwd) {
      toast.error('请先选择主项目');
      return;
    }
    setProjectFolderSubmitting(true);
    try {
      const path = await window.electronAPI.selectProjectFolder();
      if (!path) return;
      const existingRoots = base?.workspace_roots?.length ? base.workspace_roots : [cwd];
      const roots = [...new Set([...existingRoots, path].filter(Boolean))];
      await configApi.updateProject(cwd, { roots });
      await loadProjects();
    } catch (error) {
      toast.error(getApiErrorMessage(error, '追加文件夹失败'));
    } finally {
      setProjectFolderSubmitting(false);
    }
  };

  /** 从当前项目 roots 中移除一个追加目录（主根不可移除）。 */
  const handleRemoveWorkspaceRoot = async (rootToRemove: string) => {
    const base = selectedNewConversationWorkspace;
    const cwd = base?.cwd;
    if (!cwd || rootToRemove === cwd) return;
    const remaining = (base?.workspace_roots || [cwd]).filter((r) => r !== rootToRemove);
    try {
      await configApi.updateProject(cwd, { roots: remaining });
      await loadProjects();
    } catch (error) {
      toast.error(getApiErrorMessage(error, '移除目录失败'));
    }
  };

  const selectedProjectGroup = allProjectGroups.find((group) => group.id === selectedProjectId) || allProjectGroups[0] || null;
  const newChatProjectLabel = selectedNewConversationWorkspace.label || '默认项目';
  // 所选项目除主根外的追加工作区目录（用于展示与逐个移除）。
  const appendedWorkspaceRoots = useMemo(() => {
    const base = selectedNewConversationWorkspace;
    const roots = base?.workspace_roots?.length ? base.workspace_roots : (base?.cwd ? [base.cwd] : []);
    return roots.filter((root) => root !== base?.cwd);
  }, [selectedNewConversationWorkspace]);
  const filteredProjectGroups = projectPickerSearch.trim()
    ? allProjectGroups.filter((group) => {
        const query = projectPickerSearch.trim().toLowerCase();
        return `${group.label} ${group.path}`.toLowerCase().includes(query);
      })
    : allProjectGroups;
  const handleProjectPickerOpenChange = (open: boolean) => {
    setProjectPickerOpen(open);
    if (!open) setProjectPickerSearch('');
  };

  const projectSettingsSlot = (
    <DropdownMenu open={projectPickerOpen} onOpenChange={handleProjectPickerOpenChange}>
      <TextTooltip content={selectedProjectGroup?.path || selectedNewConversationWorkspace.cwd || '默认项目'}>
        <DropdownMenuTrigger asChild>
          <button
            type="button"
            className="new-chat-setting-chip"
            aria-label="选择项目"
          >
            <FolderOpen className="h-4 w-4" />
            <span className="truncate">{selectedProjectGroup?.label || selectedNewConversationWorkspace.label || '默认项目'}</span>
            <ChevronRight className="h-3.5 w-3.5 rotate-90 opacity-70" />
          </button>
        </DropdownMenuTrigger>
      </TextTooltip>
      <DropdownMenuContent align="start" className="new-chat-project-menu">
        <div className="p-2">
          <Input
            value={projectPickerSearch}
            onChange={(event) => setProjectPickerSearch(event.target.value)}
            placeholder="搜索项目"
            className="h-8 text-xs"
          />
        </div>
        <div className="max-h-[260px] overflow-y-auto custom-scrollbar px-1 pb-1">
          {filteredProjectGroups.map((group) => (
            <TextTooltip key={group.id} content={group.path} side="right">
              <button
                type="button"
                className="new-chat-project-option"
                onClick={() => {
                  setSelectedProjectId(group.id);
                  setProjectPickerSearch('');
                  setProjectPickerOpen(false);
                }}
              >
                <FolderOpen className="h-4 w-4 shrink-0" />
                <span className="min-w-0 flex-1 text-left">
                  <span className="block truncate text-sm">{group.label}</span>
                  <span className="block truncate text-[11px]" style={{ color: 'var(--fg-tertiary)' }}>
                    {group.path}
                  </span>
                </span>
                {selectedProjectId === group.id && <Check className="h-4 w-4 shrink-0" />}
              </button>
            </TextTooltip>
          ))}
          {filteredProjectGroups.length === 0 && (
            <div className="px-3 py-3 text-xs" style={{ color: 'var(--fg-tertiary)' }}>
              没有匹配的项目
            </div>
          )}
        </div>
        <div className="border-t px-1 py-1" style={{ borderColor: 'var(--border)' }}>
          <button
            type="button"
            className="new-chat-project-option"
            disabled={projectFolderSubmitting}
            onClick={() => void handleAddProjectFolder()}
          >
            {projectFolderSubmitting
              ? <Loader2 className="h-4 w-4 shrink-0 animate-spin" />
              : <FolderOpen className="h-4 w-4 shrink-0" />}
            <span className="min-w-0 flex-1 text-left">
              <span className="block truncate text-sm">添加项目文件夹</span>
              <span className="block truncate text-[11px]" style={{ color: 'var(--fg-tertiary)' }}>
                选择或新建文件夹
              </span>
            </span>
          </button>
          <button
            type="button"
            className="new-chat-project-option"
            disabled={projectFolderSubmitting}
            onClick={() => void handleAppendProjectFolder()}
          >
            {projectFolderSubmitting
              ? <Loader2 className="h-4 w-4 shrink-0 animate-spin" />
              : <Plus className="h-4 w-4 shrink-0" />}
            <span className="min-w-0 flex-1 text-left">
              <span className="block truncate text-sm">追加工作区目录</span>
              <span className="block truncate text-[11px]" style={{ color: 'var(--fg-tertiary)' }}>
                {appendedWorkspaceRoots.length > 0
                  ? `已追加 ${appendedWorkspaceRoots.length} 个目录，与所选项目组成多根工作区`
                  : '为当前所选项目追加更多目录（持久化保存）'}
              </span>
            </span>
          </button>
          {appendedWorkspaceRoots.length > 0 && (
            <div className="border-t px-3 py-2" style={{ borderColor: 'var(--border)' }}>
              {appendedWorkspaceRoots.map((folder) => (
                <div key={folder} className="flex items-center gap-1 py-0.5 text-[11px]" style={{ color: 'var(--fg-secondary)' }}>
                  <Folder className="h-3 w-3 shrink-0" />
                  <span className="min-w-0 flex-1 truncate">{folder}</span>
                  <button
                    type="button"
                    aria-label="移除该追加目录"
                    className="shrink-0 opacity-0 hover:opacity-100"
                    style={{ color: 'var(--fg-tertiary)' }}
                    onClick={() => void handleRemoveWorkspaceRoot(folder)}
                  >
                    <X className="h-3 w-3" />
                  </button>
                </div>
              ))}
            </div>
          )}
        </div>
      </DropdownMenuContent>
    </DropdownMenu>
  );

  // 离开当前对话/分支前保存输入框草稿（含编辑态）
  const saveComposerDraft = useCallback(() => {
    const conversationId = currentConversation?.id ?? NEW_COMPOSER_DRAFT_KEY;
    // 编辑态把最新编辑文本同步到 editValue，保证切树视图等重挂载场景不丢内容
    if (editTargetNodeId) setEditValue(composerValueRef.current);
    setComposerDraft(conversationId, {
      text: composerValueRef.current,
      editing: editTargetNodeId
        ? {
            targetNodeId: editTargetNodeId,
            returnNodeId: editReturnNodeId,
            toolPermissionMode: editToolPermissionMode,
          }
        : null,
    });
  }, [currentConversation?.id, editTargetNodeId, editReturnNodeId, editToolPermissionMode]);

  // 回到某对话时恢复其草稿中的编辑态（普通文本由 ChatInput 挂载时读取草稿）
  const restoreComposerDraft = useCallback(async (id: string) => {
    const draft = getComposerDraft(id);
    if (!draft?.editing) return;
    setEditValue(draft.text);
    setEditTargetNodeId(draft.editing.targetNodeId);
    setEditToolPermissionMode(draft.editing.toolPermissionMode);
    setEditReturnNodeId(draft.editing.returnNodeId);
    const { currentNodeId } = useConversationStore.getState();
    if (currentNodeId !== draft.editing.targetNodeId) {
      try {
        await switchNode(draft.editing.targetNodeId);
      } catch (error) {
        toast.error(getApiErrorMessage(error, '切换节点失败'));
      }
    }
  }, [switchNode]);

  const handleNewConversation = () => {
    saveComposerDraft();
    resetEditState();
    clearCurrentConversation();
  };
  const handleSteerQueuedMessage = useCallback(async () => {
    const head = visibleQueuedMessages[0];
    const conversationId = currentConversationIdRef.current;
    if (!head?.canSteer || !conversationId || !currentSteerRunId || steeringMessageIdsRef.current.has(head.id)) return;
    steeringMessageIdsRef.current.add(head.id);
    setSteeringQueuedMessageId(head.id);
    try {
      applyExecutionSnapshot(conversationId, await executionApi.steerQueued(conversationId, head.id, currentSteerRunId));
    } catch (error) {
      toast.error(getApiErrorMessage(error, '引导未发送，消息仍保留在队列中'));
    } finally {
      steeringMessageIdsRef.current.delete(head.id);
      setSteeringQueuedMessageId(null);
    }
  }, [visibleQueuedMessages, currentSteerRunId, applyExecutionSnapshot]);

  const handleUpdateQueuedMessage = useCallback(async (id: string, content: string) => {
    const conversationId = currentConversationIdRef.current;
    if (!conversationId) return;
    try { applyExecutionSnapshot(conversationId, await executionApi.editQueued(conversationId, id, content)); }
    catch (error) { toast.error(getApiErrorMessage(error, '修改排队消息失败')); }
  }, [applyExecutionSnapshot]);

  const handleDeleteQueuedMessage = useCallback(async (id: string) => {
    const conversationId = currentConversationIdRef.current;
    if (!conversationId) return;
    try { applyExecutionSnapshot(conversationId, await executionApi.deleteQueued(conversationId, id)); }
    catch (error) { toast.error(getApiErrorMessage(error, '删除排队消息失败')); }
  }, [applyExecutionSnapshot]);

  if (!conversationSyncCoordinatorRef.current) {
    conversationSyncCoordinatorRef.current = new ConversationSyncCoordinator();
  }
  conversationSyncCoordinatorRef.current.setOperations({
    refreshMessages,
    refreshTranscript: refreshVisibleTranscriptSnapshot,
    loadConversations,
    loadTree,
    refreshTaskState,
  });
  const scheduleConversationSync = useCallback((
    conversationId: string,
    request: ConversationSyncRequest,
  ) => (
    conversationSyncCoordinatorRef.current?.schedule(conversationId, request)
    ?? Promise.resolve({ messagesConfirmed: false })
  ), []);
  scheduleConversationSyncRef.current = scheduleConversationSync;

  useEffect(() => {
    // 数据立即归并，只有绘制等待动画帧，避免锁屏时积压完整过程快照。
    let flushFrame: number | null = null;
    const flushTranscript = () => {
      flushFrame = null;
      const state = transcriptStateRef.current;
      startTransition(() => setRenderedTranscript(state));
    };
    const applyPatch = (patch: TranscriptPatch) => {
      const state = transcriptStateRef.current;
      const branchIds = getBranchNodeIds(useConversationStore.getState().treeData?.nodes ?? [], state.nodeId);
      const result = applyTranscriptPatch(state, patch, branchIds);
      if (result.status === 'applied') {
        transcriptStateRef.current = result.state;
        if (flushFrame === null) flushFrame = requestAnimationFrame(flushTranscript);
      }
      if (result.status === 'snapshot_needed') {
        void scheduleConversationSync(patch.conversation_id, {
          reason: 'transcript-patch-calibration',
          include: ['transcript'],
          messageRetries: 0,
        });
      }
    };
    const unsubscribe = streamManager.onTranscriptPatch((patch, sourceRun) => {
      if (document.hidden) return;
      const visible = getCurrentVisibleTranscriptTip();
      if (!visible || visible.conversationId !== patch.conversation_id) return;
      if (!shouldPatchRunIntoMainConversation(sourceRun)) return;
      if (!patch.node_id) return;
      if (visible.tipNodeId !== patch.node_id) {
        const branchIds = getBranchNodeIds(useConversationStore.getState().treeData?.nodes ?? [], visible.tipNodeId);
        if (isPruneSummaryRun(sourceRun)) {
          if (branchIds.has(patch.node_id)) applyPatch(patch);
          return;
        }
        // 后台派发不含可见用户消息，节点推进以运行的锚点与目标为准。
        const targetLandedFromVisibleNode = (
          sourceRun.anchorNodeId === visible.tipNodeId && sourceRun.targetNodeId === patch.node_id
        ) || patch.operations.some((operation) =>
          operation.op === 'upsert'
          && operation.item.type === 'user_message'
          && operation.item.node_id === patch.node_id
          && operation.item.parent_node_id === visible.tipNodeId
        );
        if (!targetLandedFromVisibleNode) return;
        // 分支切换先取消待提交绘制，再走即时全量校准路径。
        if (flushFrame !== null) {
          cancelAnimationFrame(flushFrame);
          flushFrame = null;
        }
        useConversationStore.getState().setCurrentNodeIdLocal(patch.node_id);
        // 新节点落定后刷新分支结构。
        void useConversationStore.getState().loadTree(patch.conversation_id).catch(() => {});
        void (async () => {
          await loadTranscriptSnapshot(patch.conversation_id, patch.node_id);
          const current = getCurrentVisibleTranscriptTip();
          if (!current || current.conversationId !== patch.conversation_id || current.tipNodeId !== patch.node_id) return;
          const result = applyTranscriptPatch(transcriptStateRef.current, patch);
          if (result.status !== 'ignored') {
            transcriptStateRef.current = result.state;
            setRenderedTranscript(result.state);
          }
          if (result.status === 'snapshot_needed') {
            void scheduleConversationSync(patch.conversation_id, {
              reason: 'transcript-patch-calibration',
              include: ['transcript'],
              messageRetries: 0,
            });
          }
        })();
        return;
      }
      applyPatch(patch);
    });
    return () => {
      if (flushFrame !== null) cancelAnimationFrame(flushFrame);
      unsubscribe();
    };
  }, [loadTranscriptSnapshot, scheduleConversationSync]);

  const handleCopyTranscriptItem = useCallback(async (_item: TranscriptItem, text: string) => {
    try {
      await navigator.clipboard.writeText(text);
      setCopiedTranscriptRunId(_item.id);
      window.setTimeout(() => setCopiedTranscriptRunId(null), 1600);
    } catch (error) {
      toast.error(getApiErrorMessage(error, '复制失败'));
      throw error;
    }
  }, []);

  const runPlanActionStream = useCallback(async (
    action: 'answer' | 'approve' | 'reject',
    item: PlanApprovalItem | PlanQuestionItem,
    openStream: (conversationId: string, signal: AbortSignal) => AsyncGenerator<TranscriptPatch, void>,
  ) => {
    const conversationId = item.conversation_id || currentConversation?.id;
    if (!conversationId || !item.node_id || !item.plan_id) {
      setPlanError({ [item.id]: '计划动作缺少必要上下文，无法继续。' });
      return;
    }
    setPlanActionPending(action);
    setPlanError({});
    try {
      await streamManager.startPlanActionStream(
        conversationId,
        item.node_id,
        action,
        (signal) => openStream(conversationId, signal),
      );
    } catch (error) {
      void scheduleConversationSync(conversationId, {
        reason: 'plan-action-failed-calibration',
        include: ['transcript'],
        messageRetries: 0,
      });
      setPlanError({ [item.id]: error instanceof Error ? error.message : '计划动作执行失败' });
    } finally {
      setPlanActionPending(null);
    }
  }, [currentConversation?.id, scheduleConversationSync]);

  const handleApprovePlan = useCallback(async (item: PlanApprovalItem) => {
    await runPlanActionStream(
      'approve',
      item,
      (conversationId, signal) => messageApi.approvePlan(conversationId, item.plan_id, item.tool_call_id, { signal }),
    );
  }, [runPlanActionStream]);

  const handleRejectPlan = useCallback(async (item: PlanApprovalItem, feedback: string) => {
    await runPlanActionStream(
      'reject',
      item,
      (conversationId, signal) => messageApi.rejectPlan(conversationId, item.plan_id, item.tool_call_id, feedback, { signal }),
    );
  }, [runPlanActionStream]);

  const handleAnswerPlanQuestion = useCallback(async (item: PlanQuestionItem, answers: string[]) => {
    await runPlanActionStream(
      'answer',
      item,
      (conversationId, signal) => messageApi.answerPlanQuestion(conversationId, item.plan_id, item.tool_call_id, answers, { signal }),
    );
  }, [runPlanActionStream]);

  const runToolApprovalAction = useCallback(async (
    action: 'approve' | 'reject',
    item: ToolApprovalItem,
  ) => {
    const conversationId = item.conversation_id || currentConversation?.id;
    if (!conversationId || !item.node_id) {
      setToolApprovalError({ [item.id]: '工具审批缺少会话或节点信息，无法继续。' });
      return;
    }
    if (!item.tool_call_id) {
      setToolApprovalError({ [item.id]: '工具审批缺少 tool_call_id，无法继续。' });
      return;
    }
    if (!item.run_id) {
      setToolApprovalError({ [item.id]: '工具审批缺少 run_id，无法接收后续流。' });
      return;
    }
    setToolApprovalPending(`${item.id}:${action}`);
    setToolApprovalError({});
    try {
      if (action === 'approve') {
        await messageApi.approveTool(conversationId, item.tool_call_id, item.node_id);
      } else {
        await messageApi.rejectTool(conversationId, item.tool_call_id, item.node_id);
      }
      const sourceRun = streamManager.getConversationStates(conversationId)
        .find((run) => run.runId === item.run_id);
      if (sourceRun?.kind === 'subagent') return;
      void streamManager.resumeStream(item.run_id,
        conversationSubscriptionRef.current?.conversationId === conversationId
          ? conversationSubscriptionRef.current.controller.signal
          : AbortSignal.abort(),
      ).catch((error) => {
        setToolApprovalError({ [item.id]: error instanceof Error ? error.message : '工具审批后接收流失败' });
      });
    } catch (error) {
      setToolApprovalError({ [item.id]: error instanceof Error ? error.message : '工具审批失败' });
    } finally {
      setToolApprovalPending(null);
    }
  }, [currentConversation?.id]);

  const handleApproveTool = useCallback(async (item: ToolApprovalItem) => {
    await runToolApprovalAction('approve', item);
  }, [runToolApprovalAction]);

  const handleRejectTool = useCallback(async (item: ToolApprovalItem) => {
    await runToolApprovalAction('reject', item);
  }, [runToolApprovalAction]);

  const handleEditUserMessage = useCallback(async (item: UserMessageItem, text: string) => {
    if (!isTranscriptItemOnCurrentBranch(item, currentConversation?.id ?? null, currentBranchNodeIds)) return;
    const parentNodeId = item.parent_node_id;
    if (!parentNodeId) return;
    const inheritedToolPermissionMode = liveBranchToolPermissionMode ?? currentBranchToolPermissionMode ?? null;
    const attachmentRefs = getEditableUserMessageAttachmentRefs(item);
    setEditValue(text);
    setEditTargetNodeId(parentNodeId);
    setEditToolPermissionMode(inheritedToolPermissionMode);
    setEditReturnNodeId(selectedBranchTipId);
    setAttachedFiles(attachmentRefs.importFiles);
    attachedFileRefs.current = Object.fromEntries(item.import_files.map(ref => [ref.filename, ref]));
    setAttachedImageRefs(attachmentRefs.imageRefs);
    try {
      await switchNode(parentNodeId);
    } catch (error) {
      toast.error(getApiErrorMessage(error, '切换节点失败'));
    }
  }, [
    currentBranchNodeIds,
    currentBranchToolPermissionMode,
    currentConversation?.id,
    liveBranchToolPermissionMode,
    selectedBranchTipId,
    switchNode,
  ]);

  const handleCancelEdit = useCallback(async () => {
    const returnNodeId = editReturnNodeId;
    const conversationId = currentConversation?.id;
    if (conversationId) removeComposerDraft(conversationId);
    resetEditState();
    setAttachedFiles([]);
    attachedFileRefs.current = {};
    setAttachedImageRefs([]);
    if (conversationId && returnNodeId) {
      try {
        await switchNode(returnNodeId);
      } catch (error) {
        toast.error(getApiErrorMessage(error, '切换节点失败'));
      }
    }
  }, [currentConversation?.id, editReturnNodeId, switchNode, resetEditState]);

  const handleDeleteUserMessage = useCallback((item: UserMessageItem) => {
    if (!isTranscriptItemVisibleNow(item, currentConversation?.id ?? null, selectedBranchTipId)) return;
    const nodeId = getTranscriptItemNodeId(item);
    if (!nodeId || !currentConversation?.id) return;
    setDeleteMessageTarget(item);
  }, [currentConversation?.id, selectedBranchTipId]);

  const confirmDeleteMessage = async () => {
    const item = deleteMessageTarget;
    setDeleteMessageTarget(null);
    if (!item) return;
    if (!isTranscriptItemVisibleNow(item, currentConversation?.id ?? null, selectedBranchTipId)) return;
    const nodeId = getTranscriptItemNodeId(item);
    if (!nodeId || !currentConversation?.id) return;
    try {
      await deleteNode(nodeId);
    } catch (error) {
      toast.error(getApiErrorMessage(error, '删除消息失败'));
    }
  };

  const handleStopStreaming = useCallback(() => {
    const conversationId = currentConversation?.id;
    void (async () => {
      if (conversationId) {
        const localStops = currentBranchStoppableRunIds.map((runId) => streamManager.stopRun(runId));
        await Promise.allSettled(localStops);
        setBackendActiveStreamConversationCounts((current) => {
          const activeCount = streamManager.getConversationStates(conversationId)
            .filter((state) => state.status === 'streaming' || state.status === 'waiting_approval' || state.status === 'stopping')
            .length;
          const next = new Map(current);
          if (activeCount > 0) next.set(conversationId, activeCount);
          else next.delete(conversationId);
          return next;
        });
        await scheduleConversationSync(conversationId, {
          reason: 'stop-streaming',
          include: ['taskState'],
        });
      }
    })();
  }, [currentBranchStoppableRunIds, currentConversation?.id, scheduleConversationSync]);

  // 全局注册一次：任意对话的流结束（completed/error/stopped）时，
  // 按 transcript patch 完成状态清理 StreamManager 中该对话的临时状态。
  // 不依赖当前查看的是哪个对话，因此切走的对话流完成也能正确落地。
  useEffect(() => {
    const unsubscribe = streamManager.onFinish(async ({ conversationId: finishedId, runId, drained, nodeId, targetNodeId, controller }) => {
      const finishedRun = streamManager.getConversationStates(finishedId).find((state) => state.runId === runId);
      const shouldPatchMainConversation = finishedRun ? shouldPatchRunIntoMainConversation(finishedRun) : true;
      if (document.hidden) {
        const selected = useConversationStore.getState();
        const selectedTip = selected.currentNodeId || selected.currentConversation?.current_node_id || null;
        if (
          shouldPatchMainConversation && targetNodeId
          && selected.currentConversation?.id === finishedId
          && selectedTip === finishedRun?.anchorNodeId
        ) {
          selected.setCurrentNodeIdLocal(targetNodeId);
        }
        if (shouldPatchMainConversation || !finishedRun || !shouldRenderRunDraft(finishedRun)) {
          streamManager.cleanupIfController(finishedId, controller, runId);
        }
        return;
      }
      if (finishedId === currentConversationIdRef.current) {
        void refreshTaskNotifications(finishedId);
      }
      void scheduleConversationSync(finishedId, {
        reason: 'stream-finished-task-state',
        include: ['taskState'],
      });
      const needsTranscriptCalibration = shouldPatchMainConversation && !drained;

      if (!shouldPatchMainConversation || (!targetNodeId && !nodeId)) {
        if (!finishedRun || !shouldRenderRunDraft(finishedRun)) {
          streamManager.cleanupIfController(finishedId, controller, runId);
        }
        const include = finishedId === currentConversationIdRef.current
          ? ['conversations', 'tree'] as const
          : ['conversations'] as const;
        await scheduleConversationSync(finishedId, {
          reason: 'stream-finished-non-main',
          // 其他绑定节点的直接响应需要更新历史，但不改变当前分支焦点。
          include: finishedId === currentConversationIdRef.current && finishedRun?.kind === 'direct_response' && targetNodeId
            ? [...include, 'transcript']
            : [...include],
        });
        return;
      }

      if (needsTranscriptCalibration) {
        await scheduleConversationSync(finishedId, {
          reason: 'stream-attach-calibration',
          include: ['transcript', 'tree'],
          messageRetries: 0,
        });
      } else {
        await scheduleConversationSync(finishedId, {
          reason: 'stream-finished-usage',
          include: ['tree'],
        });
      }
      streamManager.cleanupIfController(finishedId, controller, runId);
    });
    return unsubscribe;
  }, [
    scheduleConversationSync,
    refreshTaskNotifications,
  ]);

  useEffect(() => {
    loadConversations();
  }, [loadConversations]);

  useEffect(() => {
    const countStreaming = (conversationId: string): number =>
      streamManager.getConversationStates(conversationId)
        .filter((state) => state.status === 'streaming' || state.status === 'waiting_approval')
        .length;
    const updateLocalStreamingIds = (changedConversationId?: string) => {
      if (changedConversationId === undefined) {
        const counts = new Map<string, number>();
        for (const conversationId of streamManager.getStreamingConversationIds()) {
          const count = countStreaming(conversationId);
          if (count > 0) counts.set(conversationId, count);
        }
        setLocalStreamingConversationCounts(counts);
        return;
      }
      setLocalStreamingConversationCounts((prev) => {
        const next = new Map(prev);
        const count = countStreaming(changedConversationId);
        if (count > 0) next.set(changedConversationId, count);
        else next.delete(changedConversationId);
        return next;
      });
    };
    updateLocalStreamingIds();
    return streamManager.subscribe(updateLocalStreamingIds);
  }, []);

  useEffect(() => {
    let cancelled = false;
    let timer: number | null = null;
    let syncing = false;
    let resyncRequested = false;
    let locallyActive = streamManager.isStreaming();

    const clearTimer = () => {
      if (timer !== null) {
        window.clearTimeout(timer);
        timer = null;
      }
    };

    const scheduleNextSync = (activeStreamCount: number) => {
      clearTimer();
      const delay = getActiveStreamPollingDelay({
        activeStreamCount,
        documentHidden: document.hidden,
      });
      if (delay === null || cancelled) return;
      timer = window.setTimeout(syncBackendActiveStreams, delay);
    };

    const syncBackendActiveStreams = async () => {
      if (cancelled) return;
      if (syncing) {
        resyncRequested = true;
        return;
      }
      syncing = true;
      if (document.hidden) {
        syncing = false;
        scheduleNextSync(0);
        return;
      }
      try {
        const activeStreams = await messageApi.getAllActiveStreams();
        if (cancelled) return;
        const counts = new Map<string, number>();
        const currentConversationId = currentConversationIdRef.current;
        const trackedConversationIds = new Set(streamManager.getStreamingConversationIds());
        if (currentConversationId) trackedConversationIds.add(currentConversationId);
        const unresolvedRunCounts = await Promise.all([...trackedConversationIds].map((conversationId) => (
          streamManager.reconcileRuns(
            conversationId,
            activeStreams.filter((item) => item.conversation_id === conversationId),
          )
        )));
        const unresolvedRunCount = unresolvedRunCounts.reduce((total, count) => total + count, 0);
        if (currentConversationId) {
          void refreshTaskNotifications(currentConversationId);
          if (useConversationStore.getState().currentConversation?.supervised) {
            void scheduleConversationSync(currentConversationId, { reason: 'supervision-progress', include: ['taskState'] });
          }
        }
        if (cancelled) return;
        for (const item of activeStreams) {
          counts.set(item.conversation_id, (counts.get(item.conversation_id) ?? 0) + 1);
          if (
            item.done
            || item.conversation_id !== currentConversationId
            || item.kind !== 'chat'
          ) {
            continue;
          }
          const subscription = conversationSubscriptionRef.current;
          if (subscription?.conversationId === item.conversation_id) {
            void streamManager.resumeStream(item.run_id, subscription.controller.signal).catch(() => {});
          }
        }
        setBackendActiveStreamConversationCounts(counts);
        scheduleNextSync(
          activeStreams.filter((item) => !item.done).length
          + unresolvedRunCount
          + (streamManager.isStreaming() ? 1 : 0),
        );
      } catch {
        if (!cancelled) setBackendActiveStreamConversationCounts(new Map());
        const conversationId = currentConversationIdRef.current;
        const hasUnresolvedRuns = conversationId
          ? streamManager.getConversationStates(conversationId).some((run) => (
              run.status === 'streaming'
              || run.status === 'waiting_approval'
              || run.status === 'stopping'
            ))
          : false;
        scheduleNextSync(hasUnresolvedRuns || streamManager.isStreaming() ? 1 : 0);
      } finally {
        syncing = false;
        if (resyncRequested && !cancelled) {
          resyncRequested = false;
          void syncBackendActiveStreams();
        }
      }
    };

    const handleStreamStateChange = () => {
      const isActive = streamManager.isStreaming();
      const shouldStart = shouldStartActiveStreamPolling({
        wasActive: locallyActive,
        isActive,
        documentHidden: document.hidden,
      });
      locallyActive = isActive;
      if (!shouldStart) return;
      clearTimer();
      void syncBackendActiveStreams();
    };

    const handleVisibilityChange = () => {
      setIsPageVisible(!document.hidden);
      if (document.hidden) {
        clearTimer();
        transcriptRequestCoordinatorRef.current?.cancelActive();
        return;
      }
      const conversationId = currentConversationIdRef.current;
      if (conversationId) {
        void scheduleConversationSync(conversationId, {
          reason: 'page-visible',
          include: ['conversations', 'tree', 'transcript', 'taskState'],
        });
      }
      void syncBackendActiveStreams();
    };

    // 续写已在父运行终态前登记；所有终态都立即校准侧栏计数。
    activeStreamSyncRef.current = () => { void syncBackendActiveStreams(); };
    const unsubscribeFinish = streamManager.onFinish(() => {
      void syncBackendActiveStreams();
    });
    const unsubscribeStreamState = streamManager.subscribe(handleStreamStateChange);

    void syncBackendActiveStreams();
    document.addEventListener('visibilitychange', handleVisibilityChange);
    return () => {
      cancelled = true;
      activeStreamSyncRef.current = () => {};
      clearTimer();
      unsubscribeFinish();
      unsubscribeStreamState();
      document.removeEventListener('visibilitychange', handleVisibilityChange);
    };
  }, [currentConversation?.id, refreshTaskNotifications, scheduleConversationSync]);

  const handleSelectConversation = async (id: string) => {
    if (id === currentConversation?.id && editTargetNodeId) return;
    saveComposerDraft();
    resetEditState();
    if (currentConversation && historyRef.current) {
      const anchor = autoScrollRef.current ? null : historyListRef.current?.getAnchor() ?? null;
      setScrollPositions(prev => ({ ...prev, [currentConversation.id]: anchor }));
    }
    pendingScrollId.current = id;
    resetEditState();
    const selected = conversations.find((conversation) => conversation.id === id);
    if (selected?.workspace?.cwd) {
      const group = allProjectGroups.find((item) => item.path === selected.workspace?.cwd);
      if (group) setSelectedProjectId(group.id);
    }
    try {
      await selectConversation(id);
      await restoreComposerDraft(id);
    } catch (error) {
      toast.error(getApiErrorMessage(error, '选择对话失败'));
    }
  };

  useLayoutEffect(() => {
    const conversationId = currentConversation?.id;
    if (!conversationId || pendingScrollId.current !== conversationId || transcriptLoading
      || transcriptStateRef.current.conversationId !== conversationId || !historyElement) return;
    const anchor = scrollPositions[conversationId];
    if (anchor) {
      const restored = historyListRef.current?.scrollToAnchor(anchor);
      const nodeLoaded = anchor.nodeId && transcriptStateRef.current.window?.nodeIds.includes(anchor.nodeId);
      if (!restored && !nodeLoaded && transcriptHasOlder && !transcriptError) {
        void loadOlderTranscript();
        return;
      }
      if (!restored && anchor.nodeId) historyListRef.current?.scrollToNode(anchor.nodeId);
      autoScrollRef.current = false;
    } else {
      scrollToBottom();
    }
    pendingScrollId.current = null;
  }, [currentConversation?.id, transcriptItems, transcriptLoading, transcriptHasOlder, transcriptError,
    historyElement, scrollPositions, loadOlderTranscript, scrollToBottom]);

  // 树与大纲跳转先补齐目标节点，再交给虚拟列表定位，不等待离屏的页面元素。
  useEffect(() => {
    if (!pendingScrollNodeId || chatViewMode !== 'chat' || transcriptLoading || !historyElement) return;
    const state = transcriptStateRef.current;
    if (state.nodeId !== selectedBranchTipId) return;
    if (!state.window?.nodeIds.includes(pendingScrollNodeId)) {
      if (transcriptHasOlder && !transcriptError) void loadOlderTranscript();
      return;
    }
    autoScrollRef.current = false;
    historyListRef.current?.scrollToNode(pendingScrollNodeId);
    clearPendingScroll();
  }, [pendingScrollNodeId, selectedBranchTipId, transcriptItems, transcriptLoading, transcriptHasOlder,
    transcriptError, historyElement, chatViewMode, clearPendingScroll, loadOlderTranscript]);

  // 对话切换后预载树数据：驱动消息操作行的分支翻页器与节点引用补全
  const activeConversationId = currentConversation?.id;
  useEffect(() => {
    if (!activeConversationId) return;
    void loadTree(activeConversationId).catch(() => {});
  }, [activeConversationId, loadTree]);

  // 兄弟分支原地切换：与消息操作行翻页器共用同一数据通路（children_ids + switchNode）
  const switchSiblingBranch = useCallback((direction: -1 | 1) => {
    const { treeData: tree, currentNodeId: tipNodeId, currentConversation: conversation } = useConversationStore.getState();
    if (!tree || !tipNodeId) return;
    if (conversation?.supervised) return;
    const node = tree.nodes.find((entry) => entry.id === tipNodeId);
    if (!node?.parent_id) return;
    const siblings = tree.nodes.find((entry) => entry.id === node.parent_id)?.children_ids ?? [];
    const index = siblings.indexOf(tipNodeId);
    const target = index === -1 ? undefined : siblings[index + direction];
    if (!target) return;
    const draft = conversation ? getComposerDraft(conversation.id) : undefined;
    saveComposerDraft();
    resetEditState();
    void switchNode(target).then(() => {
      const state = useConversationStore.getState();
      if (draft?.editing && state.currentNodeId === draft.editing.targetNodeId) {
        setEditValue(draft.text);
        setEditTargetNodeId(draft.editing.targetNodeId);
        setEditToolPermissionMode(draft.editing.toolPermissionMode);
        setEditReturnNodeId(draft.editing.returnNodeId);
      }
    }).catch(() => {});
  }, [saveComposerDraft, switchNode, resetEditState]);

  // 快捷键闭环：Ctrl+←/→ 兄弟分支切换，Ctrl+T 对话/树视图互切，Esc 停止当前分支运行
  useEffect(() => {
    const handleGlobalKeyDown = (event: KeyboardEvent) => {
      if (event.defaultPrevented) return;
      const target = event.target as HTMLElement | null;
      const isEditable = Boolean(
        target && (target.tagName === 'INPUT' || target.tagName === 'TEXTAREA' || target.isContentEditable),
      );
      if (isEditable || event.isComposing) return; // 输入框/IME 组合输入期间不触发全局快捷键
      if ((event.ctrlKey || event.metaKey) && !event.altKey && !event.shiftKey) {
        if (event.key === 'ArrowLeft' || event.key === 'ArrowRight') {
          event.preventDefault();
          switchSiblingBranch(event.key === 'ArrowLeft' ? -1 : 1);
          return;
        }
        if (event.key.toLowerCase() === 't') {
          event.preventDefault();
          if (useConversationStore.getState().currentConversation?.supervised) return;
          saveComposerDraft();
          toggleChatViewMode();
          return;
        }
        if (event.key.toLowerCase() === 'k') {
          event.preventDefault();
          if (sidebarCollapsed) setSidebarCollapsed(false);
          // 侧边栏从折叠态展开时，等待渲染与宽度过渡后再聚焦搜索框
          requestAnimationFrame(() => conversationSearchInputRef.current?.focus());
          window.setTimeout(() => conversationSearchInputRef.current?.focus(), 320);
          return;
        }
      }
      if (event.key === 'Escape' && currentBranchStoppableRunIds.length > 0) {
        // 弹层（对话框 / 菜单）打开时，Esc 优先用于关闭弹层
        if (document.querySelector('[role="dialog"][data-state="open"], [role="alertdialog"][data-state="open"], [role="menu"]')) return;
        handleStopStreaming();
      }
    };
    window.addEventListener('keydown', handleGlobalKeyDown);
    return () => window.removeEventListener('keydown', handleGlobalKeyDown);
  }, [switchSiblingBranch, toggleChatViewMode, saveComposerDraft, handleStopStreaming, currentBranchStoppableRunIds, sidebarCollapsed]);

  const handleExportMarkdown = () => {
    if (!transcriptItems.length || !currentConversation) return;
    const title = currentConversation.title || '未命名对话';
    const lines: string[] = [];
    lines.push(`# ${title}`);
    lines.push('');
    for (const item of transcriptItems) {
      if (item.type !== 'user_message' && item.type !== 'assistant_answer') continue;
      const displayContent = item.type === 'user_message' ? getUserDisplayContent(item) : item.content;
      const importFiles = item.type === 'user_message' ? getUserAttachmentNames(item) : [];
      const roleLabel = item.type === 'user_message' ? '**User**' : '**Assistant**';
      lines.push(`### ${roleLabel}`);
      lines.push('');
      for (const filename of importFiles) {
        lines.push(`- 附件: ${filename}`);
      }
      if (importFiles.length > 0) lines.push('');
      lines.push(displayContent);
      lines.push('');
      lines.push('---');
      lines.push('');
    }
    const md = lines.join('\n');
    const blob = new Blob([md], { type: 'text/markdown;charset=utf-8' });
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = `${title}.md`;
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
    URL.revokeObjectURL(url);
  };

  const handleFilesPicked = (files: File[]) => {
    for (const file of files) {
      // 延迟上传：此处只暂存本地 File，不创建对话、不写后端副本。
      pendingImportFilesRef.current.set(file.name, file);
      const ext = file.name.slice(file.name.lastIndexOf('.')).toLowerCase();
      const isImage = [
        'image/png', 'image/jpeg', 'image/gif', 'image/webp',
      ].includes(file.type) || ['.png', '.jpg', '.jpeg', '.gif', '.webp'].includes(ext);
      if (isImage) {
        const previousUrl = pendingImageUrlsRef.current.get(file.name);
        if (previousUrl) URL.revokeObjectURL(previousUrl);
        pendingImageUrlsRef.current.set(file.name, URL.createObjectURL(file));
        setAttachedImageRefs(prev => prev.some(ref => ref.filename === file.name)
          ? prev
          : [...prev, { filename: file.name, mime_type: file.type }]);
      } else {
        setAttachedFiles(prev => prev.includes(file.name) ? prev : [...prev, file.name]);
      }
    }
  };

  const handleRemoveFile = (filename: string) => {
    const conversationId = currentConversation?.id;
    const blobId = attachedImageRefs.find(ref => ref.filename === filename)?.blob?.blob_id;
    if (conversationId && blobId) importAssetPreviewCache.remove(conversationId, blobId);
    delete attachedFileRefs.current[filename];
    const pendingUrl = pendingImageUrlsRef.current.get(filename);
    if (pendingUrl) {
      URL.revokeObjectURL(pendingUrl);
      pendingImageUrlsRef.current.delete(filename);
    }
    pendingImportFilesRef.current.delete(filename);
    setAttachedFiles(prev => prev.filter(f => f !== filename));
    setAttachedImageRefs(prev => prev.filter(ref => ref.filename !== filename));
  };

  const getImportAssetPreviewUrl = (filename: string, conversationId = currentConversation?.id) => {
    const pendingUrl = pendingImageUrlsRef.current.get(filename);
    if (pendingUrl) return pendingUrl;
    if (!conversationId) return '';
    const blobId = attachedImageRefs.find(ref => ref.filename === filename)?.blob?.blob_id;
    return blobId ? importAssetPreviewCache.peek(conversationId, blobId) ?? '' : '';
  };

  const handlePreviewImage = async (filename: string) => {
    const conversationId = currentConversation?.id;
    const blobId = attachedImageRefs.find(ref => ref.filename === filename)?.blob?.blob_id;
    const url = getImportAssetPreviewUrl(filename, conversationId)
      || (conversationId && blobId ? await importAssetPreviewCache.load(conversationId, blobId) : '');
    if (!url) return;
    if (useConversationStore.getState().currentConversation?.id !== conversationId) return;
    setPreviewImage({ name: filename, url });
  };

  const handleSend = async (
    val: string,
    modelId?: string,
    providerId?: string,
    toolPermissionMode?: ToolPermissionMode,
    promptId?: string | null,
    promptMode?: 'override' | 'append',
    followUpMode: FollowUpMode = useUiPreferencesStore.getState().followUpMode,
    sendParentNodeId?: string | null,
    goalOptions?: { tokenBudget: number | null; replace: boolean },
  ) => {
    if (!val.trim()) return;
    autoScrollRef.current = true;
    requestAnimationFrame(scrollToBottom);

    let conversationId = currentConversation?.id;
    const supervised = currentConversation ? Boolean(currentConversation.supervised)
      : toolPermissionMode === 'supervised' || toolPermissionDraftRef.current.mode === 'supervised';
    const composerDraftKey = currentConversation?.id ?? NEW_COMPOSER_DRAFT_KEY;
    const importFiles = attachedFiles.map(filename => ({ filename, blob: attachedFileRefs.current[filename]?.blob }));
    const imageRefs = attachedImageRefs.map(ref => ({ ...ref }));
    const hasPendingAttachments = pendingImportFilesRef.current.size > 0;
    const clearAttachments = () => {
      if (hasPendingAttachments) {
        for (const url of pendingImageUrlsRef.current.values()) URL.revokeObjectURL(url);
        pendingImageUrlsRef.current.clear();
        pendingImportFilesRef.current.clear();
      }
      if (importFiles.length > 0) setAttachedFiles([]);
      attachedFileRefs.current = {};
      if (imageRefs.length > 0) setAttachedImageRefs([]);
    };
    const { currentReasoningEffort, currentThinkingEnabled } = useModelStore.getState();
    const buildRequest = (parentNodeId: string): SendMessageRequest => ({
      content: val,
      parent_node_id: parentNodeId,
      focus_new_node: true,
      model_id: modelId,
      provider_id: providerId,
      reasoning_effort: currentReasoningEffort,
      thinking_enabled: currentThinkingEnabled,
      tool_permission_mode: toolPermissionMode ?? (editTargetNodeId ? editToolPermissionMode ?? undefined : undefined),
      task_context_mode: taskContextMode,
      import_files: importFiles.length > 0 ? importFiles : undefined,
      image_refs: imageRefs.length > 0 ? imageRefs.map(ref => ({ filename: ref.filename, blob: ref.blob! })) : undefined,
    });
    // 新对话与附件副本都推迟到发送时才创建/上传：不导入文件就不会产生空对话。
    const slashMatch = slashRegistry.match(val);
    const slashCommand = slashMatch?.command ?? null;
    let createdConversationId: string | null = null;
    let createdConversationNodeId: string | null = null;
    let titleInput = '';
    if (!conversationId) {
      const titleProviderId = modelConfig?.conversation_title_provider;
      const titleProvider = titleProviderId ? modelConfig?.provider[titleProviderId] : undefined;
      if (supportsConversationTitles(titleProvider)) {
        const args = slashMatch?.args.trim() ?? '';
        if (!slashCommand) titleInput = stripFileMention(val).trim();
        else if (slashCommand.dispatch_kind !== 'direct_response'
          && !(slashCommand.name === 'goal' && ['edit', 'pause', 'resume', 'clear'].includes(args))) {
          titleInput = stripFileMention(args).trim();
        }
      }
      const newConv = await createConversation({
        title: titleInput ? '' : val.slice(0, 20),
        prompt_id: promptId || undefined,
        prompt_mode: promptId ? promptMode : undefined,
        workspace: workspaceForCreateRequest(),
        multi_agent_mode: modelConfig?.tools?.default_multi_agent_mode,
        supervised,
      });
      conversationId = newConv.id;
      createdConversationId = newConv.id;
      createdConversationNodeId = newConv.current_node_id;
    }
    if (hasPendingAttachments) {
      try {
        for (const file of pendingImportFilesRef.current.values()) {
          const uploaded = await conversationApi.uploadImport(conversationId, file);
          const reference = [...imageRefs, ...importFiles].find(ref => ref.filename === file.name)!;
          reference.blob = uploaded.blob;
        }
      } catch (error) {
        // 上传失败回退到发送前状态：若本次新建了对话则删除，附件暂存保留以便重试。
        if (createdConversationId) {
          await deleteConversation(createdConversationId).catch(() => {});
        }
        toast.error(getApiErrorMessage(error, '上传附件失败'));
        return;
      }
    }
    const sendNodeId = sendParentNodeId ?? resolveSendNodeId({
      editTargetNodeId,
      currentNodeId,
      // 新对话是发送内 await 创建的，闭包里的 currentConversation 仍是本次 render 快照（null），
      // 须用创建返回值中的 current_node_id 作父节点，否则新对话首条消息无法解析发送目标。
      conversationCurrentNodeId: createdConversationNodeId ?? currentConversation?.current_node_id,
    });
    const streamNodeId = resolveSlashStreamNodeId({
      sendNodeId,
      streamTargetPolicy: slashCommand?.stream_target_policy,
    });
    const request = sendNodeId ? buildRequest(sendNodeId) : null;
    if (createdConversationId && request && titleInput) {
      void generateConversationTitle(createdConversationId, titleInput).catch(() => {});
    }

    if (conversationId && request && supervised) {
      // 首轮配置已在创建时保存，监督侧栏据此初始化；之后主输入框只调整执行者。
      if (!createdConversationId && modelId && providerId) await useConversationStore.getState().updateConversationModel(
        conversationId, modelId, providerId, currentReasoningEffort, currentThinkingEnabled,
      );
      const sidebar = await conversationApi.openSidebar(conversationId);
      await sendToSupervisor(sidebar, request);
      if (currentConversationIdRef.current === conversationId) {
        setRightPanelView('sidebar');
        setOutlineCollapsed(false);
        clearAttachments();
        resetEditState();
      }
      activeStreamSyncRef.current();
      void refreshTaskState(conversationId);
      if (getComposerDraft(composerDraftKey)?.text === val) removeComposerDraft(composerDraftKey);
      return;
    }

    if (conversationId && request && slashCommand?.name === 'goal') {
      const command = slashMatch?.args.trim() ?? '';
      if (!goalOptions && (command === '' || command === 'edit')) {
        setGoalEditorOpen(true);
      } else if (!goalOptions && (command === 'pause' || command === 'resume')) {
        applyExecutionSnapshot(conversationId, await executionApi.setGoalStatus(conversationId, command === 'pause' ? 'paused' : 'active'));
      } else if (!goalOptions && command === 'clear') {
        applyExecutionSnapshot(conversationId, await executionApi.clearGoal(conversationId));
      } else {
        applyExecutionSnapshot(conversationId, await executionApi.setGoal(conversationId, { ...request, content: command },
          goalOptions?.tokenBudget ?? (goalOptions ? null : goal?.token_budget ?? null), goalOptions?.replace ?? Boolean(goal)));
      }
      if (!goalOptions) {
        if (currentConversationIdRef.current === conversationId) resetEditState();
        if (getComposerDraft(composerDraftKey)?.text === val) removeComposerDraft(composerDraftKey);
      }
      void refreshTaskState(conversationId);
      return;
    }

    if (conversationId && request && shouldQueueForMainThread({ currentBranchHasStreamingChat: currentBranchHasStreamingChat || (goal?.status === 'active' && goal.node_id === sendNodeId), slashCommand })) {
      if (followUpMode === 'steer' && !slashCommand) {
        if (!currentSteerRunId) throw new Error('当前任务不支持引导，请使用排队');
        const key = JSON.stringify([conversationId, currentSteerRunId, val, request.import_files, request.image_refs]);
        if (steerSubmissionRef.current?.key !== key) {
          steerSubmissionRef.current = { key, messageId: createQueuedMessageId() };
        }
        await messageApi.steer(conversationId, {
          expected_run_id: currentSteerRunId, message_id: steerSubmissionRef.current.messageId, content: val,
          import_files: request.import_files, image_refs: request.image_refs,
        });
        if (steerSubmissionRef.current?.key === key) steerSubmissionRef.current = null;
        if (currentConversationIdRef.current === conversationId) {
          clearAttachments();
          resetEditState();
        }
        if (getComposerDraft(composerDraftKey)?.text === val) removeComposerDraft(composerDraftKey);
        return;
      }
      const state = await executionApi.enqueue(conversationId, createQueuedMessageId(), request, currentBranchStreamingRunIds);
      applyExecutionSnapshot(conversationId, state);
      if (currentConversationIdRef.current === conversationId) {
        clearAttachments();
        resetEditState();
      }
      if (getComposerDraft(composerDraftKey)?.text === val) removeComposerDraft(composerDraftKey);
      return;
    }

    if (!conversationId || !sendNodeId || !request) {
      throw new Error('无法确定消息父节点');
    }

    clearAttachments();
    resetEditState();
    removeComposerDraft(composerDraftKey);
    // 第三个参数是乐观渲染的用户气泡文本（显示用户输入的原文）。
    // 推理设置从 modelStore 的当前值读取（已确认值），随请求透传。
    void startStreaming(
      conversationId,
      request,
      val,
      streamNodeId,
      sendNodeId ?? null,
    ).catch((err) => {
      console.error('发送失败:', err);
    });
  };

  const goalControl = currentConversation?.supervised ? null : <GoalBar key={currentConversation?.id ?? 'new'} goal={goal} open={goalEditorOpen} onOpenChange={setGoalEditorOpen}
    onSave={async (objective, tokenBudget) => {
      const model = useModelStore.getState();
      await handleSend(`/goal ${objective}`, model.currentModel ?? undefined, model.currentProvider ?? undefined,
        toolPermissionDraftRef.current.mode, undefined, undefined, 'queue', undefined, { tokenBudget, replace: Boolean(goal) });
    }}
    onStatus={async (status) => {
      const id = currentConversationIdRef.current;
      if (id) {
        applyExecutionSnapshot(id, await executionApi.setGoalStatus(id, status));
        await refreshTaskState(id);
      }
    }}
    onClear={async () => {
      const id = currentConversationIdRef.current;
      if (id) applyExecutionSnapshot(id, await executionApi.clearGoal(id));
    }} />;

  const handleSendRef = useRef<typeof handleSend>(handleSend);
  handleSendRef.current = handleSend;

  // 失败运行在原节点和原编号恢复；已完成回答的重试仍从父节点建立分支。
  // 编辑分叉将对应用户文本填入输入框进入编辑态（与编辑用户消息同一条通路）。
  const handleRetry = useCallback(async (item: AssistantAnswerItem | RunStatusItem) => {
    if (item.type === 'run_status') {
      if (!item.run_id) return;
      try {
        const subscriptionSignal = conversationSubscriptionRef.current?.controller.signal;
        await streamManager.retryRun(item.run_id, async () => {
          transcriptRequestCoordinatorRef.current?.cancelActive();
          const runRevisions = { ...transcriptStateRef.current.runRevisions };
          delete runRevisions[item.run_id!];
          transcriptStateRef.current = { ...transcriptStateRef.current, runRevisions };
          await refreshVisibleTranscriptSnapshot(item.conversation_id);
        }, subscriptionSignal);
      } catch (error) {
        toast.error(getApiErrorMessage(error, '重试失败'));
      }
      return;
    }
    const { treeData: tree, currentConversation: conversation } = useConversationStore.getState();
    if (!tree || !conversation?.id) return;
    const node = tree.nodes.find((entry) => entry.id === item.node_id);
    const parentNodeId = node?.parent_id;
    const userText = node?.user_content ?? '';
    if (!parentNodeId || !userText) return;
    const toolPermissionMode = retryToolPermissionModeRef.current ?? undefined;
    await switchNode(parentNodeId);
    await handleSendRef.current(
      userText,
      undefined,
      undefined,
      toolPermissionMode,
      undefined,
      undefined,
      undefined,
      parentNodeId,
    );
  }, [refreshVisibleTranscriptSnapshot, switchNode]);

  const handleEditBranchAnswer = useCallback(async (item: AssistantAnswerItem) => {
    const { treeData: tree } = useConversationStore.getState();
    if (!tree) return;
    const node = tree.nodes.find((entry) => entry.id === item.node_id);
    const parentNodeId = node?.parent_id;
    const userText = node?.user_content ?? '';
    if (!parentNodeId || !userText) return;
    const inheritedToolPermissionMode = liveBranchToolPermissionMode ?? currentBranchToolPermissionMode ?? null;
    setEditValue(userText);
    setEditTargetNodeId(parentNodeId);
    setEditToolPermissionMode(inheritedToolPermissionMode);
    setEditReturnNodeId(selectedBranchTipId);
    try {
      await switchNode(parentNodeId);
    } catch (error) {
      toast.error(getApiErrorMessage(error, '切换节点失败'));
    }
  }, [liveBranchToolPermissionMode, currentBranchToolPermissionMode, selectedBranchTipId, switchNode]);

  const handleJumpToMessage = (target: TranscriptScrollTarget) => {
    if (target.nodeId) useConversationStore.setState({ pendingScrollNodeId: target.nodeId });
  };

  const outline = useMemo(() => {
    const nodes = treeData?.nodes ?? [];
    return [...getBranchNodeIds(nodes, selectedBranchTipId)].reverse()
      .map((id) => nodes.find((node) => node.id === id))
      .filter((node) => node && node.user_content)
      .map((node) => ({ text: parseFileMention(node!.user_content)?.cleanContent ?? node!.user_content, nodeId: node!.id, messageId: null }));
  }, [treeData, selectedBranchTipId]);

  const renderTranscriptItem = (item: TranscriptItem, defaultItem: React.ReactNode) => {
    const nodeId = getTranscriptItemNodeId(item);
    return (
      <div
        role="presentation"
        className="w-full"
        data-transcript-item-id={item.id}
        data-transcript-message-id={getTranscriptItemMessageId(item) || undefined}
        data-transcript-node-id={nodeId || undefined}
      >
        {defaultItem}
      </div>
    );
  };

  const getNotificationLabel = (notification: TaskNotificationRecord) => {
    const status = String(notification.status);
    const consumption = status === 'delivered' ? '已消费'
      : status === 'delivering' ? '消费中'
        : status === 'delivery_failed' ? '消费失败' : '未消费';
    return `通知 · ${notification.delivery_node_id ? '已绑定' : '未绑定'} · ${consumption}`;
  };

  const renderRunNotifications = (runId: string) => (taskNotificationsByRunId.get(runId) ?? []).map((notification) => {
    const status = String(notification.status);
    const consumed = status === 'delivered';
    return (
      <div key={String(notification.id)} className="flex items-center gap-2 border-t px-3 py-2 text-xs" style={{ borderColor: 'var(--border)', color: 'var(--fg-tertiary)' }}>
        <Bell className="h-3.5 w-3.5 shrink-0" style={{ color: 'var(--icon-accent)' }} />
        <span className="min-w-0 flex-1 truncate">
          {getNotificationLabel(notification)}
        </span>
        {!notification.delivery_node_id && (status === 'unbound' || consumed) && (
          <TextTooltip content="绑定到所选节点">
            <button
              type="button"
              className="hover-row rounded border-0 bg-transparent p-1"
              onClick={(event) => {
                event.stopPropagation();
                void handleBindTaskNotification(String(notification.id));
              }}
              style={{ color: 'var(--fg-tertiary)' }}
              aria-label="绑定通知"
            >
              <MessageSquare className="h-3.5 w-3.5" />
            </button>
          </TextTooltip>
        )}
        {(status === 'unbound' || status === 'bound' || status === 'delivering') && (
          <TextTooltip content="取消通知">
            <button
              type="button"
              className="hover-row rounded border-0 bg-transparent p-1"
              onClick={(event) => {
                event.stopPropagation();
                void handleDeleteTaskNotification(String(notification.id));
              }}
              style={{ color: 'var(--fg-tertiary)' }}
              aria-label="取消通知"
            >
              <X className="h-3.5 w-3.5" />
            </button>
          </TextTooltip>
        )}
      </div>
    );
  });

  const renderSideRunActions = (draft: SideRunDraft) => (
    <>
      {(draft.run.status === 'streaming' || draft.run.status === 'waiting_approval') && (
        <TextTooltip content="停止">
          <Button
            type="button"
            variant="ghost"
            size="icon-xs"
            className="app-run-action-button"
            onClick={(event) => {
              event.stopPropagation();
              void streamManager.stopRun(draft.run.runId);
            }}
            aria-label="停止"
          >
            <Square className="h-3.5 w-3.5" />
          </Button>
        </TextTooltip>
      )}
      {(draft.run.kind !== 'command' || ['completed', 'error', 'stopped'].includes(draft.run.status))
        && !(taskNotificationsByRunId.get(draft.run.runId) ?? []).some((notification) =>
          notification.status === 'unbound' || notification.status === 'bound' || notification.status === 'delivering') && (
        <TextTooltip content="关闭">
          <Button
            type="button"
            variant="ghost"
            size="icon-xs"
            className="app-run-action-button"
            onClick={(event) => {
              event.stopPropagation();
              if (draft.run.kind === 'command') {
                void runsApi.observe(draft.run.runId).then(() => {
                  if (selectedSideRunId === draft.run.runId) setSelectedSideRunId(null);
                  streamManager.cleanupRun(draft.run.runId);
                }).catch((error) => {
                  toast.error(getApiErrorMessage(error, '消费命令结果失败'));
                });
                return;
              }
              if (selectedSideRunId === draft.run.runId) setSelectedSideRunId(null);
              if (currentConversation?.id) hideSideRun(currentConversation.id, draft.run.runId);
              streamManager.cleanupRun(draft.run.runId);
            }}
            aria-label="关闭"
          >
            <X className="h-3.5 w-3.5" />
          </Button>
        </TextTooltip>
      )}
    </>
  );

  const renderTaskPanel = () => (
    <div className="flex min-h-0 flex-1 flex-col gap-2 overflow-y-auto overflow-x-hidden px-3 pb-4 custom-scrollbar">
      <div className="flex h-8 shrink-0 items-center justify-between px-1">
        <span className="text-xs font-semibold" style={{ color: 'var(--fg-tertiary)' }}>
          任务上下文
        </span>
        <div className="flex items-center gap-2">
          <span className="text-xs" style={{ color: 'var(--fg-secondary)' }}>
            {currentConversation?.supervised ? '固定接入' : taskContextMode === 'attached' ? '接入' : '隔离'}
          </span>
          <TextTooltip content={taskContextMode === 'attached' ? '下一条消息接入任务上下文' : '下一条消息不接入任务上下文'}>
            <Switch
              size="sm"
              checked={Boolean(currentConversation?.supervised) || taskContextMode === 'attached'}
              disabled={Boolean(currentConversation?.supervised)}
              onCheckedChange={(checked) => setTaskContextMode(checked ? 'attached' : 'detached')}
              aria-label="切换下一条消息的任务上下文"
            />
          </TextTooltip>
        </div>
      </div>
      {!taskPanelItem && (
        <div className="rounded-lg border px-3 py-4 text-sm" style={{ borderColor: 'var(--border)', color: 'var(--fg-tertiary)' }}>
          当前对话暂无任务。
        </div>
      )}
      {taskPanelItem && (() => {
        const item = taskPanelItem;
        const statusColor = item.task.status === 'blocked'
          ? 'var(--destructive)'
          : 'var(--icon-accent)';
        return (
          <div
            key="active-task"
            className="app-run-list-row cursor-default p-3"
          >
            <div className="flex min-w-0 items-center gap-2">
              <span className="flex h-5 w-5 shrink-0 items-center justify-center rounded-full" style={{ color: statusColor }}>
                {item.running || item.stopping ? (
                  <Loader2 className="h-3.5 w-3.5 animate-spin" />
                ) : item.task.status === 'blocked' ? (
                  <X className="h-3.5 w-3.5" />
                ) : (
                  <span className="h-2 w-2 rounded-full" style={{ background: statusColor }} />
                )}
              </span>
              <div className="min-w-0 flex-1">
                <div className="truncate text-sm font-semibold" style={{ color: 'var(--fg-secondary)' }}>
                  {item.title}
                </div>
              </div>
              <span className="shrink-0 text-xs" style={{ color: statusColor }}>
                {item.statusLabel}
              </span>
            </div>
            <div className="mt-2 flex flex-col gap-1 pl-7 text-xs" style={{ color: 'var(--fg-tertiary)' }}>
              <div className="truncate" style={{ color: 'var(--fg-secondary)' }}>
                {item.progressText}
              </div>
              {item.task.detail && (
                <div className="line-clamp-2">{item.task.detail}</div>
              )}
              {item.steps.length > 0 && (
                <div className="mt-1 flex flex-col gap-1.5">
                  {item.steps.map((step) => {
                    const stepColor = step.step.status === 'blocked'
                      ? 'var(--destructive)'
                      : step.step.status === 'completed'
                        ? 'var(--fg-tertiary)'
                        : 'var(--icon-accent)';
                    return (
                      <div key={step.step.position} className="min-w-0">
                        {step.stageHeading && (
                          <div className="mb-2 mt-3 text-sm font-semibold" style={{ color: 'var(--fg-85)' }}>{step.stageHeading}</div>
                        )}
                      <div className={`flex min-w-0 items-start gap-2 ${step.step.stage ? 'pl-2' : ''}`}>
                        <span className="mt-0.5 flex h-4 w-4 shrink-0 items-center justify-center" style={{ color: stepColor }}>
                          {step.step.status === 'completed' ? (
                            <Check className="h-3 w-3" />
                          ) : step.running ? (
                            <Loader2 className="h-3 w-3 animate-spin" />
                          ) : step.step.status === 'blocked' ? (
                            <X className="h-3 w-3" />
                          ) : (
                            <span className="h-1.5 w-1.5 rounded-full" style={{ background: stepColor }} />
                          )}
                        </span>
                        <div className="min-w-0 flex-1">
                          <div className="flex min-w-0 items-center gap-2">
                            <span className="min-w-0 flex-1 truncate" style={{ color: 'var(--fg-secondary)' }}>
                              {step.step.position}. {step.title}
                            </span>
                            <span className="shrink-0" style={{ color: stepColor }}>
                              {step.statusLabel}
                            </span>
                          </div>
                          {step.step.detail && step.step.detail !== step.step.title && (
                            <div className="mt-0.5 line-clamp-2">{step.step.detail}</div>
                          )}
                          {step.step.evidence_summary && (
                            <div className="mt-0.5 truncate">{step.step.evidence_summary}</div>
                          )}
                        </div>
                      </div>
                      </div>
                    );
                  })}
                </div>
              )}
            </div>
          </div>
        );
      })()}
    </div>
  );

  const renderCommandRunBody = (run: StreamState) => {
    const commandOutput = run.timeline?.command_output;
    const resultData = run.timeline?.run_result?.data;
    const commandResult = resultData && typeof resultData === 'object'
      ? resultData as Record<string, unknown>
      : null;
    const exitCode = typeof commandResult?.exit_code === 'number'
      ? commandResult.exit_code
      : null;
    const durationSeconds = typeof commandResult?.duration_seconds === 'number'
      ? commandResult.duration_seconds
      : null;
    const command = (typeof run.metadata.command === 'string' ? run.metadata.command : '')
      || run.summary
      || run.runId;
    const cwd = typeof run.metadata.cwd === 'string' ? run.metadata.cwd : '';
    return (
      <div className="flex flex-col gap-2">
        <div className="rounded border px-3 py-2 text-xs" style={{ borderColor: 'var(--border)', color: 'var(--fg-tertiary)' }}>
          <div className="truncate">{command}</div>
          {cwd && <div className="truncate">cwd: {cwd}</div>}
          {(exitCode !== null || durationSeconds !== null) && (
            <div>
              {exitCode !== null ? `exit: ${exitCode}` : ''}
              {durationSeconds !== null ? ` · ${durationSeconds}s` : ''}
            </div>
          )}
        </div>
        {commandOutput && (commandOutput.stdout || commandOutput.stderr) ? (
          <CommandOutput key={run.runId} stdout={commandOutput.stdout} stderr={commandOutput.stderr} />
        ) : run.status === 'streaming' ? (
          <div className="flex items-center gap-2 px-3 py-2 text-sm" style={{ color: 'var(--fg-tertiary)' }}>
            <Loader2 className="h-4 w-4 animate-spin" style={{ color: 'var(--icon-accent)' }} />
            <span>运行中...</span>
          </div>
        ) : null}
        {getStreamStatusLabel(run.status, run.errorMessage) && (
          <div className="text-xs text-destructive">
            {getStreamStatusLabel(run.status, run.errorMessage)}
          </div>
        )}
      </div>
    );
  };

  const renderSideRunBody = (draft: SideRunDraft) => (
    <div className="flex flex-col gap-2">
      {draft.showPendingBubble && draft.run.kind !== 'subagent' && (
        <div
          className="max-w-full rounded-lg px-3 py-2 text-sm prose prose-sm prose-invert max-w-none [&_p]:m-0"
          style={{
            background: 'linear-gradient(160deg, color-mix(in srgb, var(--accent-soft) 45%, transparent), color-mix(in srgb, var(--accent-soft) 25%, transparent))',
            border: '0.5px solid color-mix(in srgb, var(--icon-accent) 28%, transparent)',
            color: 'var(--fg-85)',
          }}
        >
          <MarkdownView content={draft.run.pendingUserMessage || ''} />
        </div>
      )}
      {draft.run.kind === 'command' && renderCommandRunBody(draft.run)}
      {draft.showStreamBlock && draft.run.kind === 'subagent' && (
        <TranscriptList
          items={selectedRunTranscript.runId === draft.run.runId ? selectedRunTranscript.state.items : []}
          isLoading={selectedRunTranscript.runId === draft.run.runId && selectedRunTranscript.loading}
          transcriptError={selectedRunTranscript.runId === draft.run.runId ? selectedRunTranscript.error : null}
          onCopyItem={handleCopyTranscriptItem}
          onApprovePlan={handleApprovePlan}
          onRejectPlan={handleRejectPlan}
          onAnswerPlanQuestion={handleAnswerPlanQuestion}
          onApproveTool={handleApproveTool}
          onRejectTool={handleRejectTool}
          planActionPending={planActionPending}
          planErrorByItem={planError}
          toolApprovalPending={toolApprovalPending}
          toolApprovalErrorByItem={toolApprovalError}
          renderItem={renderTranscriptItem}
        />
      )}
      {draft.showStreamBlock && draft.run.kind !== 'command' && draft.run.kind !== 'subagent' && (
        <div className="min-w-0">
          {draft.run.content && (
            <div
              className="max-w-full min-w-0 rounded-lg px-3 py-2 text-sm leading-relaxed prose prose-sm max-w-none [&_p]:m-0"
              style={{ color: 'var(--fg-secondary)' }}
            >
              <MarkdownView content={draft.run.content} />
            </div>
          )}
          {!draft.run.content && draft.run.status === 'streaming' && (
            <div className="flex items-center gap-2 px-3 py-2 text-sm" style={{ color: 'var(--fg-tertiary)' }}>
              <Loader2 className="h-4 w-4 animate-spin" style={{ color: 'var(--icon-accent)' }} />
              <span>运行中...</span>
            </div>
          )}
          {getStreamStatusLabel(draft.run.status, draft.run.errorMessage) && (
            <div className="mt-1 text-xs text-destructive">
              {getStreamStatusLabel(draft.run.status, draft.run.errorMessage)}
            </div>
          )}
        </div>
      )}
    </div>
  );

  const renderWorkflowOverview = (item: SideRunGroupItem<SideRunDraft>) => {
    const progressSteps = getWorkflowProgressSteps(item.run);
    return (
      <div className="flex flex-col gap-3">
        <div className="rounded-lg border p-3" style={{ borderColor: 'var(--border)', background: 'var(--bg-button-secondary)' }}>
          <div className="mb-2 text-xs font-semibold" style={{ color: 'var(--fg-secondary)' }}>流程进度</div>
          {progressSteps.length === 0 ? (
            <div className="text-sm" style={{ color: 'var(--fg-tertiary)' }}>等待 workflow 事件。</div>
          ) : (
            <div className="flex flex-col gap-2">
              {progressSteps.map((step) => (
                <div key={step.key} className="flex min-w-0 items-center gap-2 text-sm">
                  <span
                    className="h-2 w-2 shrink-0 rounded-full"
                    style={{ background: step.status === 'completed' ? 'var(--fg-tertiary)' : step.status === 'error' ? 'var(--destructive)' : 'var(--icon-accent)' }}
                  />
                  <span className="min-w-0 flex-1 truncate" style={{ color: 'var(--fg-secondary)' }}>{step.label}</span>
                  <span className="text-xs" style={{ color: 'var(--fg-tertiary)' }}>{step.status}</span>
                </div>
              ))}
            </div>
          )}
        </div>
        <div className="rounded-lg border p-3" style={{ borderColor: 'var(--border)', background: 'var(--bg-button-secondary)' }}>
          <div className="mb-2 text-xs font-semibold" style={{ color: 'var(--fg-secondary)' }}>子步骤</div>
          {item.steps.length === 0 ? (
            <div className="text-sm" style={{ color: 'var(--fg-tertiary)' }}>暂无可展开的步骤详情。</div>
          ) : (
            <div className="flex flex-col gap-1.5">
              {item.steps.map((step) => (
                <button
                  key={step.run.runId}
                  type="button"
                  className="flex min-w-0 items-center gap-2 rounded-lg border px-2.5 py-2 text-left transition-colors"
                  style={{ borderColor: 'var(--border)', background: 'transparent', color: 'var(--fg-secondary)' }}
                  onClick={() => setSelectedSideRunId(step.run.runId)}
                >
                  <span className="min-w-0 flex-1 truncate text-sm">{getSideRunTitle(step.run)}</span>
                  {(taskNotificationsByRunId.get(step.run.runId) ?? []).map((notification) => (
                    <span key={String(notification.id)} className="truncate text-xs" style={{ color: 'var(--fg-tertiary)' }}>
                      {getNotificationLabel(notification)}
                    </span>
                  ))}
                  <span className="text-xs" style={{ color: getSideRunStatusColor(step.run) }}>{getSideRunStatusText(step.run)}</span>
                </button>
              ))}
            </div>
          )}
        </div>
      </div>
    );
  };

  return (
    <ConversationLinks onPreview={(target, conversationId) => {
      setPreviewRequest({ ...target, conversationId });
      setRightPanelView('files');
      setOutlineCollapsed(false);
    }}
      className={cn('flex h-full', resizingSidebar && 'is-sidebar-resizing')}
      style={{ background: 'var(--bg-surface)' }}
    >
      {/* Left conversation list (collapsible) */}
      <nav
        className={cn(
          'app-sidebar',
          sidebarCollapsed && 'app-sidebar-collapsed',
          resizingSidebar === 'left' && 'is-resizing',
        )}
        style={{ width: `${sidebarCollapsed ? 56 : leftSidebarWidth}px` }}
      >
        <div className="app-sidebar-topbar">
          {!sidebarCollapsed && (
            <TextTooltip content="新对话">
              <button
                type="button"
                className={cn('app-new-chat-action', !currentConversation && 'is-active')}
                onClick={handleNewConversation}
              >
                <Plus className="h-4 w-4 shrink-0" />
                <span>新对话</span>
              </button>
            </TextTooltip>
          )}
          <TextTooltip content={sidebarCollapsed ? '展开侧边栏' : '收起侧边栏'}>
            <Button
              variant="ghost"
              size="sm"
              className="app-panel-toggle"
              onClick={() => setSidebarCollapsed(!sidebarCollapsed)}
              aria-label={sidebarCollapsed ? '展开侧边栏' : '收起侧边栏'}
            >
              {sidebarCollapsed ? <PanelLeftOpen className="h-5 w-5" /> : <PanelLeftClose className="h-5 w-5" />}
            </Button>
          </TextTooltip>
        </div>

        {!sidebarCollapsed && (
          <>
            <div className="app-sidebar-search">
              <Search className="h-3.5 w-3.5 shrink-0" />
              <Input
                ref={conversationSearchInputRef}
                value={conversationSearch}
                onChange={(event) => setConversationSearch(event.target.value)}
                placeholder="搜索项目或对话"
                className="h-8 border-0 bg-transparent px-1 text-xs shadow-none focus-visible:ring-0"
              />
              <kbd className="app-search-kbd">⌘K</kbd>
            </div>
            <div className="app-sidebar-projects custom-scrollbar">
              {projectGroups.map((group) => {
                const visible = getVisibleProjectConversations(group);
                const selectedProject = selectedProjectId === group.id && !currentConversation;
                return (
                  <div
                    key={group.id}
                    ref={(element) => {
                      if (element) projectGroupRefs.current.set(group.id, element);
                      else projectGroupRefs.current.delete(group.id);
                    }}
                    className={cn('app-project-group', draggingProjectId === group.id && 'is-dragging')}
                    onDragOver={(event) => handleProjectDragOver(event, group.id)}
                    onDrop={(event) => event.preventDefault()}
                  >
                    <TextTooltip content={group.path} side="right">
                      <div
                        className={cn('app-project-row', selectedProject && 'is-active')}
                        role="button"
                        tabIndex={0}
                        aria-expanded={!group.isCollapsed}
                        draggable
                        onDragStart={(event) => handleProjectDragStart(event, group.id)}
                        onDragEnd={handleProjectDragEnd}
                        onClick={() => {
                          if (projectDragMovedRef.current) return;
                          setSelectedProjectId(group.id);
                          toggleProjectCollapsed(group.id);
                        }}
                        onKeyDown={(event) => {
                          if (event.target !== event.currentTarget) return;
                          if (event.key === 'Enter' || event.key === ' ') {
                            event.preventDefault();
                            event.currentTarget.click();
                          }
                        }}
                      >
                        <div className="min-w-0 flex flex-1 items-center gap-0.5">
                          <FolderOpen className="h-4 w-4 shrink-0" />
                          <span className="app-project-name">{group.label}</span>
                        </div>
                        <DropdownMenu>
                          <TextTooltip content="项目操作" side="right">
                            <DropdownMenuTrigger asChild>
                              <Button
                                variant="ghost"
                                size="sm"
                                className="app-session-more"
                                onClick={(e) => e.stopPropagation()}
                                aria-label={`项目操作：${group.label}`}
                              >
                                <MoreHorizontal className="h-4 w-4" />
                              </Button>
                            </DropdownMenuTrigger>
                          </TextTooltip>
                          <DropdownMenuContent>
                            <DropdownMenuItem onClick={() => openProjectRename(group.path, group.label)}>
                              <Pencil className="h-4 w-4 mr-2" />
                              重命名
                            </DropdownMenuItem>
                            <DropdownMenuItem onClick={() => toggleProjectVisible(group.path, (projectConfigs[group.path]?.visible ?? true) === false)}>
                              <FolderOpen className="h-4 w-4 mr-2" />
                              {projectConfigs[group.path]?.visible === false ? '显示项目' : '隐藏项目'}
                            </DropdownMenuItem>
                            <DropdownMenuItem onClick={() => handleDeleteProjectFromMenu(group.path)}>
                              <Trash2 className="h-4 w-4 mr-2" />
                              删除项目
                            </DropdownMenuItem>
                          </DropdownMenuContent>
                        </DropdownMenu>
                        <TextTooltip content="在此项目新建对话">
                          <Button
                            variant="ghost"
                            size="sm"
                            className="app-session-more"
                            aria-label={`在${group.label}中新建对话`}
                            onClick={(event) => {
                              event.stopPropagation();
                              setSelectedProjectId(group.id);
                              handleNewConversation();
                              setChatViewMode('chat');
                            }}
                          >
                            <Plus className="h-4 w-4" />
                          </Button>
                        </TextTooltip>
                      </div>
                    </TextTooltip>
                    {!group.isCollapsed && (
                      <div className="app-session-list">
                        {visible.items.map((c) => {
                          const isSelected = c.id === currentConversation?.id;
                          const runningCount = activeStreamConversationCounts.get(c.id) ?? 0;
                          const isRunning = runningCount > 0;
                          return (
                            <TextTooltip key={c.id} content={c.title || '未命名'} side="right">
                              <div
                                className={cn('app-session-row', isSelected && 'is-active')}
                                onClick={() => handleSelectConversation(c.id)}
                              >
                                <span className="app-session-title">{c.title || '未命名'}</span>
                                {isRunning && (
                                  <span className="app-session-running inline-flex items-center gap-1" aria-label={`正在运行 ${runningCount} 个任务`}>
                                    <Loader2 className="h-3.5 w-3.5" />
                                    {runningCount > 1 && <span className="text-[10px] tabular-nums">{runningCount}</span>}
                                  </span>
                                )}
                                <span className="app-session-time">{formatConversationTime(c.updated_at)}</span>
                                <DropdownMenu>
                                  <TextTooltip content="对话操作" side="right">
                                    <DropdownMenuTrigger asChild>
                                      <Button
                                        variant="ghost"
                                        size="sm"
                                        className="app-session-more"
                                        onClick={(e) => e.stopPropagation()}
                                        aria-label={`对话操作：${c.title || '未命名'}`}
                                      >
                                        <MoreHorizontal className="h-4 w-4" />
                                      </Button>
                                    </DropdownMenuTrigger>
                                  </TextTooltip>
                                  <DropdownMenuContent>
                                    <DropdownMenuItem onClick={() => handleRenameClick(c.id, c.title)}>
                                      <Pencil className="h-4 w-4 mr-2" />
                                      重命名
                                    </DropdownMenuItem>
                                    <DropdownMenuItem onClick={() => setConversationDeleteTarget(c.id)}>
                                      <X className="h-4 w-4 mr-2" />
                                      删除对话
                                    </DropdownMenuItem>
                                  </DropdownMenuContent>
                                </DropdownMenu>
                              </div>
                            </TextTooltip>
                          );
                        })}
                        {visible.canExpand && (
                          <button
                            type="button"
                            className="app-sidebar-inline-action"
                            onClick={() => toggleHistoryExpanded(group.id)}
                          >
                            展开 {visible.hiddenCount} 个更多会话
                          </button>
                        )}
                        {visible.canCollapse && (
                          <button
                            type="button"
                            className="app-sidebar-inline-action"
                            onClick={() => toggleHistoryExpanded(group.id)}
                          >
                            收起
                          </button>
                        )}
                      </div>
                    )}
                  </div>
                );
              })}
            </div>
          </>
        )}

        <div className="app-sidebar-footer">
          <TextTooltip content="设置">
            <button
              type="button"
              className="app-sidebar-action"
              onClick={() => openSettings('providers')}
            >
              <Settings className="h-4 w-4 shrink-0" />
              {!sidebarCollapsed && <span>设置</span>}
            </button>
          </TextTooltip>
        </div>
        {!sidebarCollapsed && (
          <div
            role="separator"
            aria-orientation="vertical"
            aria-label="调整左侧栏宽度"
            aria-valuemin={LEFT_SIDEBAR_WIDTH.minWidth}
            aria-valuemax={LEFT_SIDEBAR_WIDTH.maxWidth}
            aria-valuenow={leftSidebarWidth}
            tabIndex={0}
            className="sidebar-resize-handle sidebar-resize-handle-left"
            onPointerDown={(event) => beginSidebarResize(event, 'left')}
            onKeyDown={(event) => adjustSidebarWidthFromKeyboard(event, 'left')}
          />
        )}
      </nav>

      {/* Center: title bar + content (chat or tree) */}
      <section
        className="flex-1 flex flex-col overflow-hidden relative"
        style={{ background: 'var(--bg-surface)' }}
        onDragOver={(event) => {
          if (chatViewMode !== 'chat' || !event.dataTransfer.types.includes('Files')) return;
          event.preventDefault();
          event.dataTransfer.dropEffect = 'copy';
        }}
        onDrop={(event) => {
          if (chatViewMode !== 'chat' || !event.dataTransfer.types.includes('Files')) return;
          event.preventDefault();
          handleFilesPicked(Array.from(event.dataTransfer.files));
        }}
      >
        {/* Title bar with segmented view toggle */}
        <div
          className="app-pane-header justify-between gap-2"
          style={{ background: 'var(--bg-surface)', borderBottom: '0.5px solid var(--border)' }}
        >
          <span className="min-w-0 truncate font-semibold" style={{ color: 'var(--fg-secondary)' }}>{currentConversation ? currentConversation.title || '未命名对话' : '请选择对话'}</span>
          <div className="flex items-center gap-2">
            <div className="view-toggle" role="tablist" aria-label="视图切换">
              <button
                type="button"
                role="tab"
                aria-selected={chatViewMode === 'chat'}
                className={cn('view-toggle-btn', chatViewMode === 'chat' && 'is-active')}
                onClick={() => setChatViewMode('chat')}
              >
                <MessageSquare />对话
              </button>
              <button
                type="button"
                role="tab"
                aria-selected={chatViewMode === 'tree'}
                disabled={Boolean(currentConversation?.supervised)}
                className={cn('view-toggle-btn', chatViewMode === 'tree' && 'is-active')}
                onClick={() => { saveComposerDraft(); setChatViewMode('tree'); }}
              >
                <Network />树
              </button>
            </div>
            <TextTooltip content="导出为 Markdown">
              <Button
                variant="ghost"
                size="sm"
                className="h-8 w-8 p-0"
                onClick={handleExportMarkdown}
                disabled={!transcriptItems.length}
                aria-label="导出为 Markdown"
              >
                <Download className="h-4 w-4" />
              </Button>
            </TextTooltip>
          </div>
        </div>

        {/* Chat view */}
        {chatViewMode === 'chat' && (
          !currentConversation && transcriptItems.length === 0 ? (
            <div className="new-chat-stage">
              <div className="new-chat-center">
                <h1 className="new-chat-title">{`我们应该在 ${newChatProjectLabel} 中做些什么？`}</h1>
                <div className="new-chat-composer-wrap">
                  <ChatInput
                    key={`new:${editTargetNodeId ?? ''}:${editValue ?? ''}`}
                    variant="composer"
                    settingsSlot={projectSettingsSlot}
                    headerSlot={goalControl}
                    onOpenGoal={() => setGoalEditorOpen(true)}
                  onSend={handleSend}
                    onStop={currentBranchStoppableRunIds.length > 0 ? handleStopStreaming : undefined}
                    isStreaming={currentBranchHasStreamingChat || (goal?.status === 'active' && goal.node_id === selectedBranchTipId)}
                    canSteer={Boolean(currentSteerRunId)}
                    disabled={currentBranchHasStreamingChat}
                    conversationId={null}
                    onValueChange={handleComposerValueChange}
                    editValue={editValue}
                    isEditing={Boolean(editTargetNodeId)}
                    onCancelEdit={handleCancelEdit}
                    attachedFiles={attachedFiles}
                    attachedImages={attachedImageRefs.map(ref => ({
                      filename: ref.filename,
                      url: getImportAssetPreviewUrl(ref.filename),
                    }))}
                    onFilesPicked={handleFilesPicked}
                    onRemoveFile={handleRemoveFile}
                    onPreviewImage={handlePreviewImage}
                    queuedMessages={visibleQueuedMessages}
                    onUpdateQueuedMessage={handleUpdateQueuedMessage}
                    onDeleteQueuedMessage={handleDeleteQueuedMessage}
                    onSteerQueuedMessage={handleSteerQueuedMessage}
                    steeringQueuedMessageId={steeringQueuedMessageId}
                    toolPermissionDraft={toolPermissionDraft}
                    getToolPermissionDraft={getToolPermissionDraft}
                    onToolPermissionDraftChange={updateToolPermissionDraft}
                    onToolPermissionModeChange={handleToolPermissionModeChange}
                  />
                </div>
              </div>
            </div>
          ) : (
            <>
              <div
                ref={historyContainerRef}
                className={cn(
                  'chat-history-scroll w-full flex-1 overflow-y-scroll pt-4 flex flex-col items-center custom-scrollbar',
                  isScrolling && 'scrollbar-visible'
                )}
                onScroll={handleScroll}
                onWheel={(event) => {
                  const container = historyRef.current;
                  if (event.deltaY < 0 && container && container.scrollTop < container.clientHeight) void loadOlderTranscript();
                }}
              >
                <div
                  className="flex flex-col px-4"
                  style={{ width: 'min(var(--content-max-width), 100%)' }}
                >
                  {transcriptHasOlder && <button type="button" className="py-2 text-xs" style={{ color: 'var(--fg-tertiary)' }}
                    disabled={transcriptLoading} onClick={() => void loadOlderTranscript()}>
                    {transcriptLoading ? '正在加载更早消息…' : '加载更早消息'}
                  </button>}
                  <TranscriptList
                    key={currentConversation?.id}
                    ref={historyListRef}
                    scrollParent={historyElement ?? undefined}
                    followOutput={() => autoScrollRef.current}
                    bottomPadding={Math.max(composerHeight + 40, 140)}
                    items={transcriptItems}
                    pendingUserItems={pendingUserItems}
                    isLoading={transcriptLoading}
                    transcriptError={transcriptError}
                    onCopyItem={handleCopyTranscriptItem}
                    onEditUserMessage={currentConversation?.supervised ? undefined : handleEditUserMessage}
                    onDeleteUserMessage={currentConversation?.supervised ? undefined : handleDeleteUserMessage}
                    onRetry={currentConversation?.supervised ? undefined : handleRetry}
                    onEditBranchAnswer={currentConversation?.supervised ? undefined : handleEditBranchAnswer}
                    onApprovePlan={handleApprovePlan}
                    onRejectPlan={handleRejectPlan}
                    onAnswerPlanQuestion={handleAnswerPlanQuestion}
                    onApproveTool={handleApproveTool}
                    onRejectTool={handleRejectTool}
                    planActionPending={planActionPending}
                    planErrorByItem={planError}
                    toolApprovalPending={toolApprovalPending}
                    toolApprovalErrorByItem={toolApprovalError}
                    renderItem={renderTranscriptItem}
                  />
                </div>
              </div>
              <div
                aria-hidden="true"
                className="pointer-events-none absolute bottom-0 left-0 right-[12px] z-[9] h-[150px]"
                style={{
                  background: 'linear-gradient(180deg, color-mix(in srgb, var(--bg-surface) 0%, transparent), var(--bg-surface) 72%)',
                }}
              />
              {showScrollToBottom && (
                <TextTooltip content="跳转到最新消息">
                  <Button
                    variant="outline"
                    size="icon-lg"
                    className="absolute left-1/2 z-10 -translate-x-1/2 rounded-full shadow-md"
                    style={{ bottom: composerHeight + 32, background: 'var(--bg-surface)' }}
                    onClick={() => {
                      autoScrollRef.current = true;
                      scrollToBottom();
                      setShowScrollToBottom(false);
                    }}
                    aria-label="跳转到最新消息"
                  >
                    <ArrowDown className="size-5" />
                  </Button>
                </TextTooltip>
              )}
              <footer ref={composerRef} className="absolute bottom-4 left-1/2 -translate-x-1/2 max-w-[calc(100%-48px)] z-10" style={{ width: 'min(var(--content-max-width), 100%)' }}>
                <ChatInput
                  key={`${currentConversation?.id ?? 'new'}:${editTargetNodeId ?? ''}:${editValue ?? ''}`}
                  headerSlot={goalControl}
                  onOpenGoal={() => setGoalEditorOpen(true)}
                  onSend={handleSend}
                  onStop={currentBranchStoppableRunIds.length > 0 ? handleStopStreaming : undefined}
                  isStreaming={currentBranchHasStreamingChat || (goal?.status === 'active' && goal.node_id === selectedBranchTipId)}
                  canSteer={!currentConversation?.supervised && Boolean(currentSteerRunId)}
                  disabled={!currentConversation?.supervised && currentBranchHasStreamingChat}
                  conversationId={currentConversation?.id || null}
                  onValueChange={handleComposerValueChange}
                  editValue={editValue}
                  isEditing={Boolean(editTargetNodeId)}
                  onCancelEdit={handleCancelEdit}
                  attachedFiles={attachedFiles}
                  attachedImages={attachedImageRefs.map(ref => ({
                    filename: ref.filename,
                    url: getImportAssetPreviewUrl(ref.filename),
                  }))}
                  onFilesPicked={handleFilesPicked}
                  onRemoveFile={handleRemoveFile}
                  onPreviewImage={handlePreviewImage}
                  queuedMessages={visibleQueuedMessages}
                  onUpdateQueuedMessage={currentConversation?.supervised ? undefined : handleUpdateQueuedMessage}
                  onDeleteQueuedMessage={currentConversation?.supervised ? undefined : handleDeleteQueuedMessage}
                  onSteerQueuedMessage={currentConversation?.supervised ? undefined : handleSteerQueuedMessage}
                  steeringQueuedMessageId={steeringQueuedMessageId}
                  toolPermissionDraft={toolPermissionDraft}
                  getToolPermissionDraft={getToolPermissionDraft}
                  onToolPermissionDraftChange={updateToolPermissionDraft}
                  onToolPermissionModeChange={handleToolPermissionModeChange}
                />
              </footer>
            </>
          )
        )}

        {/* Tree view */}
        {chatViewMode === 'tree' && (
          <div className="flex-1 overflow-hidden">
            <TreeView />
          </div>
        )}
      </section>

      {/* Right panel */}
      <aside
          className={cn(
            'app-right-panel flex flex-col shrink-0 transition-[width] duration-200 overflow-hidden',
            resizingSidebar === 'right' && 'is-resizing',
          )}
          style={{
            display: chatViewMode === 'chat' ? undefined : 'none',
            width: `${outlineCollapsed ? 56 : activeRightPanelWidth}px`,
            background: 'var(--bg-surface)',
            borderLeft: '0.5px solid var(--border)',
          }}
        >
          {!outlineCollapsed && (
            <div
              role="separator"
              aria-orientation="vertical"
              aria-label="调整右侧栏宽度"
              aria-valuemin={activeRightPanelConfig.minWidth}
              aria-valuemax={activeRightPanelConfig.maxWidth}
              aria-valuenow={activeRightPanelWidth}
              tabIndex={0}
              className="sidebar-resize-handle sidebar-resize-handle-right"
              onPointerDown={(event) => beginSidebarResize(event, 'right')}
              onKeyDown={(event) => adjustSidebarWidthFromKeyboard(event, 'right')}
            />
          )}
          <div className="app-pane-header"
               style={{ background: 'var(--bg-surface)' }}>
            {!outlineCollapsed && (
              <div
                className="app-right-panel-tabs flex min-w-0 flex-1 items-center gap-1 overflow-x-auto"
                onWheel={(event) => { event.currentTarget.scrollLeft += event.deltaY; }}
              >
                <Button
                  variant={rightPanelView === 'outline' ? 'secondary' : 'ghost'}
                  size="sm"
                  className="h-8 shrink-0 gap-1.5 px-2 text-xs"
                  onClick={() => setRightPanelView('outline')}
                >
                  <FileText className="h-3.5 w-3.5" />
                  大纲
                </Button>
                <Button
                  variant={rightPanelView === 'sidebar' ? 'secondary' : 'ghost'}
                  size="sm"
                  className="h-8 shrink-0 gap-1.5 px-2 text-xs"
                  disabled={!currentConversation}
                  onClick={() => setRightPanelView('sidebar')}
                  aria-label={currentConversation?.supervised ? '监督者' : '侧边对话'}
                >
                  <MessageSquare className="h-3.5 w-3.5" />
                  {currentConversation?.supervised ? '监督者' : '侧边对话'}
                </Button>
                <Button
                  variant={rightPanelView === 'side' ? 'secondary' : 'ghost'}
                  size="sm"
                  className="h-8 shrink-0 gap-1.5 px-2 text-xs"
                  onClick={() => setRightPanelView('side')}
                  aria-label="运行"
                >
                  <MessageSquare className="h-3.5 w-3.5" />
                  <span className="min-w-0 truncate">运行</span>
                  {sideRunTopLevelCount > 0 && (
                    <span
                      className="ml-0.5 rounded-full px-1.5 py-0.5 text-[10px]"
                      style={{ background: 'var(--bg-button-tertiary-hover)', color: 'var(--fg-secondary)' }}
                    >
                      {sideRunTopLevelCount}
                    </span>
                  )}
                </Button>
                <Button
                  variant={rightPanelView === 'terminal' ? 'secondary' : 'ghost'}
                  size="sm"
                  className="h-8 shrink-0 gap-1.5 px-2 text-xs"
                  onClick={() => setRightPanelView('terminal')}
                  aria-label="终端"
                >
                  <TerminalSquare className="h-3.5 w-3.5" />
                  终端
                </Button>
                <Button
                  variant={rightPanelView === 'tasks' ? 'secondary' : 'ghost'}
                  size="sm"
                  className="h-8 shrink-0 gap-1.5 px-2 text-xs"
                  onClick={() => setRightPanelView('tasks')}
                  aria-label="任务"
                >
                  <Check className="h-3.5 w-3.5" />
                  <span className="min-w-0 truncate">任务</span>
                  {taskPanelOpenCount > 0 && (
                    <span
                      className="ml-0.5 rounded-full px-1.5 py-0.5 text-[10px]"
                      style={{ background: 'var(--bg-button-tertiary-hover)', color: 'var(--fg-secondary)' }}
                    >
                      {taskPanelOpenCount}
                    </span>
                  )}
                </Button>
                <Button
                  variant={rightPanelView === 'review' ? 'secondary' : 'ghost'}
                  size="sm"
                  className="h-8 shrink-0 gap-1.5 px-2 text-xs"
                  onClick={() => setRightPanelView('review')}
                  aria-label="审查"
                >
                  <FileText className="h-3.5 w-3.5" />
                  <span className="min-w-0 truncate">审查</span>
                </Button>
                <Button
                  variant={rightPanelView === 'files' ? 'secondary' : 'ghost'}
                  size="sm"
                  className="h-8 shrink-0 gap-1.5 px-2 text-xs"
                  onClick={() => setRightPanelView('files')}
                  aria-label="文件"
                >
                  <Folder className="h-3.5 w-3.5" />
                  <span className="min-w-0 truncate">文件</span>
                </Button>
              </div>
            )}
            <div className="app-right-panel-toggle-zone">
              <TextTooltip content={outlineCollapsed ? '展开侧边面板' : '收起侧边面板'}>
                <Button
                  variant="ghost"
                  size="sm"
                  className="app-panel-toggle"
                  onClick={() => setOutlineCollapsed(!outlineCollapsed)}
                  aria-label={outlineCollapsed ? '展开侧边面板' : '收起侧边面板'}
                >
                  {outlineCollapsed ? <PanelRightOpen className="h-5 w-5" /> : <PanelRightClose className="h-5 w-5" />}
                </Button>
              </TextTooltip>
            </div>
          </div>

          {!outlineCollapsed && (
            <>
              {rightPanelView === 'outline' ? (
                <div className="min-h-0 flex-1 overflow-y-auto overflow-x-hidden custom-scrollbar">
                  {outline.map((item, idx) => (
                    <TextTooltip key={idx} content={item.text} side="left">
                      <div
                        className="app-outline-item flex items-center py-2 px-3 cursor-pointer rounded-lg mx-2 my-0.5"
                        onClick={() => handleJumpToMessage({
                          messageId: item.messageId,
                          nodeId: item.nodeId,
                        })}
                      >
                        <span className="min-w-0 flex-1 truncate text-sm">{item.text}</span>
                      </div>
                    </TextTooltip>
                  ))}
                </div>
              ) : rightPanelView === 'sidebar' ? (
                currentConversation && <SidebarConversation key={currentConversation.id} parentConversationId={currentConversation.id} supervised={currentConversation.supervised} />
              ) : rightPanelView === 'review' ? (
                <ReviewPanel conversationId={currentConversation?.id} items={transcriptItems} roots={fileBrowserRoots} />
              ) : rightPanelView === 'tasks' ? (
                renderTaskPanel()
              ) : rightPanelView === 'files' || rightPanelView === 'terminal' ? null : selectedSideRunItem ? (
                <div className="flex min-h-0 flex-1 flex-col">
                  <div className="flex shrink-0 items-center gap-2 px-3 pb-3">
                    <Button
                      variant="ghost"
                      size="sm"
                      className="h-8 px-2"
                      onClick={() => {
                        const createdByRunId = selectedSideRunItem.run.createdByRunId;
                        const parentRun = createdByRunId
                          ? activeRunStates.find((run) => run.runId === createdByRunId)
                          : null;
                        const nextRunId = parentRun && SIDE_RUN_KINDS.has(parentRun.kind)
                          ? parentRun.runId
                          : null;
                        setSelectedSideRunId(nextRunId);
                      }}
                    >
                      <ArrowLeft className="h-3.5 w-3.5" />
                    </Button>
                    <div className="min-w-0 flex-1">
                      <div className="truncate text-sm font-semibold" style={{ color: 'var(--fg-secondary)' }}>
                        {getSideRunTitle(selectedSideRunItem.run)}
                      </div>
                      <div className="text-xs" style={{ color: 'var(--fg-tertiary)' }}>
                        {getSlashRunLabel(selectedSideRunItem.run.kind, selectedSideRunItem.run.pendingUserMessage)} · {selectedSideRunItem.run.runId.slice(0, 12)}
                      </div>
                    </div>
                    <div className="flex shrink-0 items-center gap-1">
                      {renderSideRunActions(selectedSideRunItem.draft)}
                    </div>
                  </div>
                  {renderRunNotifications(selectedSideRunItem.run.runId)}
                  <div className="min-h-0 flex-1 overflow-y-auto overflow-x-hidden px-3 pb-4 custom-scrollbar">
                    {selectedSideRunItem.run.kind === 'workflow' && renderWorkflowOverview(selectedSideRunItem)}
                    {selectedSideRunItem.run.kind !== 'workflow' && renderSideRunBody(selectedSideRunItem.draft)}
                  </div>
                </div>
              ) : (
                <div className="flex min-h-0 flex-1 flex-col gap-3 overflow-y-auto overflow-x-hidden px-3 pb-4 custom-scrollbar">
                  {sideRunTopLevelCount === 0 && (
                    <div className="rounded-lg border px-3 py-4 text-sm" style={{ borderColor: 'var(--border)', color: 'var(--fg-tertiary)' }}>
                      暂无运行任务。
                    </div>
                  )}
                  {sideRunGroups.map((group) => (
                    <section key={group.kind} className="flex flex-col gap-2">
                      <div className="px-1 text-xs font-semibold" style={{ color: 'var(--fg-tertiary)' }}>
                        {getSideRunGroupLabel(group.kind)}
                      </div>
                      {group.runs.map((item) => (
                        <div
                          key={item.run.runId}
                          role="button"
                          tabIndex={0}
                          className="app-run-list-row p-0 text-left"
                          onClick={() => setSelectedSideRunId(item.run.runId)}
                          onKeyDown={(event) => {
                            if (event.key !== 'Enter' && event.key !== ' ') return;
                            event.preventDefault();
                            setSelectedSideRunId(item.run.runId);
                          }}
                        >
                          <div className="flex items-center gap-2 px-3 py-2">
                            <div className="min-w-0 flex-1">
                              <div className="truncate text-sm font-semibold" style={{ color: 'var(--fg-secondary)' }}>
                                {getSideRunTitle(item.run)}
                              </div>
                              <div className="mt-0.5 flex min-w-0 items-center gap-1.5 text-xs" style={{ color: 'var(--fg-tertiary)' }}>
                                <span className="truncate">{getSlashRunLabel(item.run.kind, item.run.pendingUserMessage)}</span>
                                <span>·</span>
                                <span>{item.run.runId.slice(0, 12)}</span>
                              </div>
                            </div>
                            <span className="shrink-0 text-xs" style={{ color: getSideRunStatusColor(item.run) }}>
                              {getSideRunStatusText(item.run)}
                            </span>
                            <div className="flex shrink-0 items-center gap-1">
                              {renderSideRunActions(item.draft)}
                            </div>
                          </div>
                          {item.run.kind === 'workflow' && item.steps.length > 0 && (
                            <div className="border-t px-3 py-2 text-xs" style={{ borderColor: 'var(--border)', color: 'var(--fg-tertiary)' }}>
                              {item.steps.length} 个子步骤
                            </div>
                          )}
                          {renderRunNotifications(item.run.runId)}
                        </div>
                      ))}
                    </section>
                  ))}
                </div>
              )}
            </>
          )}
          <TerminalPanel visible={!outlineCollapsed && rightPanelView === 'terminal' && chatViewMode === 'chat'} cwd={fileBrowserWorkspace?.cwd || fileBrowserRoots[0]} />
          <div
            className="flex min-h-0 flex-1 flex-col"
            style={{ display: outlineCollapsed || rightPanelView !== 'files' ? 'none' : undefined }}
          >
            <ConversationFileBrowser request={previewRequest} conversationId={currentConversation?.id} conversations={conversations} roots={fileBrowserRoots}
              visible={activePage === 'chat' && chatViewMode === 'chat' && !outlineCollapsed && rightPanelView === 'files'} />
          </div>
        </aside>

      {/* Rename dialog */}
      <Dialog open={renameDialogOpen} onOpenChange={(open) => !open && handleRenameCancel()}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>重命名对话</DialogTitle>
          </DialogHeader>
          <Input
            autoFocus
            value={renameTitle}
            onChange={(e) => setRenameTitle(e.target.value)}
            placeholder="请输入新标题"
            onFocus={(e) => e.currentTarget.select()}
            onKeyDown={(e) => e.key === 'Enter' && handleRenameConfirm()}
          />
          <DialogFooter>
            <Button variant="outline" onClick={handleRenameCancel}>取消</Button>
            <Button onClick={handleRenameConfirm} disabled={renameSubmitting}>{renameSubmitting ? <Loader2 className="h-4 w-4 animate-spin" /> : '确认'}</Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      {/* Project rename dialog */}
      <Dialog open={projectRenameDialogOpen} onOpenChange={(open) => !open && cancelProjectRename()}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>重命名项目</DialogTitle>
          </DialogHeader>
          <Input
            autoFocus
            value={projectRenameLabel}
            onChange={(e) => setProjectRenameLabel(e.target.value)}
            placeholder="请输入项目名称"
            onFocus={(e) => e.currentTarget.select()}
            onKeyDown={(e) => e.key === 'Enter' && confirmProjectRename()}
          />
          <DialogFooter>
            <Button variant="outline" onClick={cancelProjectRename}>取消</Button>
            <Button onClick={confirmProjectRename} disabled={projectRenameSubmitting}>{projectRenameSubmitting ? <Loader2 className="h-4 w-4 animate-spin" /> : '确认'}</Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      {/* Project delete confirm dialog */}
      <Dialog open={!!projectDeletePath} onOpenChange={(open) => !open && setProjectDeletePath(null)}>
        <DialogContent className="max-w-[420px]">
          <DialogHeader>
            <DialogTitle>删除项目</DialogTitle>
            <DialogDescription>
              将删除项目「{allProjectGroups.find((g) => g.path === projectDeletePath)?.label || projectDeletePath}」及其全部对话历史。此操作不可撤销。
            </DialogDescription>
          </DialogHeader>
          <DialogFooter>
            <Button variant="outline" onClick={() => setProjectDeletePath(null)}>取消</Button>
            <Button variant="destructive" onClick={() => void confirmProjectDelete()}>删除项目</Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      {/* Conversation delete confirm dialog */}
      <Dialog open={!!conversationDeleteTarget} onOpenChange={(open) => !open && setConversationDeleteTarget(null)}>
        <DialogContent className="max-w-[420px]">
          <DialogHeader>
            <DialogTitle>删除对话</DialogTitle>
            <DialogDescription>
              将删除对话「{conversations.find((c) => c.id === conversationDeleteTarget)?.title || '未命名'}」及其全部历史。此操作不可撤销。
            </DialogDescription>
          </DialogHeader>
          <DialogFooter>
            <Button variant="outline" onClick={() => setConversationDeleteTarget(null)}>取消</Button>
            <Button variant="destructive" onClick={() => void confirmConversationDelete()}>删除对话</Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      {/* Message delete confirm dialog */}
      <Dialog open={!!deleteMessageTarget} onOpenChange={(open) => !open && setDeleteMessageTarget(null)}>
        <DialogContent className="max-w-[420px]">
          <DialogHeader>
            <DialogTitle>删除消息</DialogTitle>
            <DialogDescription>
              将删除这条消息及其后续分支。此操作不可撤销。
            </DialogDescription>
          </DialogHeader>
          <DialogFooter>
            <Button variant="outline" onClick={() => setDeleteMessageTarget(null)}>取消</Button>
            <Button variant="destructive" onClick={() => void confirmDeleteMessage()}>删除消息</Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      {/* Image preview dialog */}
      <Dialog open={!!previewImage} onOpenChange={(open) => { if (!open) setPreviewImage(null); }}>
        <DialogContent className="max-w-[92vw] max-h-[92vh] flex flex-col">
          <DialogHeader>
            <DialogTitle className="truncate">{previewImage?.name}</DialogTitle>
          </DialogHeader>
          <div className="flex min-h-0 flex-1 items-center justify-center overflow-auto rounded-md"
               style={{ background: 'var(--bg-button-tertiary-hover)' }}>
            {previewImage && (
              <img
                src={previewImage.url}
                alt={previewImage.name}
                className="max-h-[78vh] max-w-full object-contain"
              />
            )}
          </div>
        </DialogContent>
      </Dialog>
    </ConversationLinks>
  );
}
