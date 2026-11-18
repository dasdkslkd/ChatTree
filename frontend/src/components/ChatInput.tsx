import { cn } from '@/lib/utils'
import { Button } from '@/components/ui/button'
import { Label } from '@/components/ui/label'
import { Switch } from '@/components/ui/switch'
import { TextTooltip } from '@/components/ui/text-tooltip'
import {
  Dialog,
  DialogContent,
  DialogHeader,
  DialogTitle,
  DialogFooter,
} from '@/components/ui/dialog'
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuRadioGroup,
  DropdownMenuRadioItem,
  DropdownMenuTrigger,
} from '@/components/ui/dropdown-menu'
import { ArrowUp, ChevronDown, Share2, X, Settings, Square, Plus, FileText, Pencil, Trash2, Check, Loader2 } from 'lucide-react'
import { getApiErrorMessage } from '../api/errors';
import { useState, useEffect, useLayoutEffect, useMemo, useRef, useDeferredValue, type ReactNode } from 'react'
import { toast } from '@/utils/toast'
import { useModelStore } from '../store/modelStore'
import { usePromptStore } from '../store/promptStore'
import { useNavigationStore } from '../store/navigationStore'
import { useUiPreferencesStore, type FollowUpMode } from '../store/uiPreferencesStore'
import { useConversationStore } from '../store/conversationStore'
import { slashRegistry } from '../services/slashRegistry'
import type { ToolPermissionMode } from '../types/message'
import type { Conversation } from '../types/conversation'
import type { SlashCommandInfo } from '../types/slash'
import {
  TOOL_PERMISSION_MODE_OPTIONS,
  getPendingToolPermissionMode,
  markToolPermissionModeSent,
  selectToolPermissionMode,
  type ToolPermissionDraft,
} from '../utils/toolPermissionDraft'
import {
  NEW_COMPOSER_DRAFT_KEY,
  getComposerDraft,
} from '../utils/composerDraft'
import {
  applyReferNodeCompletion,
  applySlashCommandCompletion,
  getReferNodeCompletionCandidates,
  getReferNodeCompletionState,
  getSlashCompletionCandidates,
} from '../utils/slashRuntime'

type SystemPromptMode = 'override' | 'append';
type SuggestionItem =
  | { kind: 'slash'; key: string; command: SlashCommandInfo }
  | { kind: 'node'; key: string; node: ReturnType<typeof getReferNodeCompletionCandidates>[number] };

interface Props {
  onSend: (
    value: string,
    modelId?: string,
    providerId?: string,
    toolPermissionMode?: ToolPermissionMode,
    promptId?: string | null,
    promptMode?: SystemPromptMode,
    followUpMode?: FollowUpMode,
  ) => Promise<void>;
  onStop?: () => void;
  isStreaming?: boolean;
  canSteer?: boolean;
  disabled: boolean;
  conversationId: string | null;
  editValue?: string | null;
  isEditing?: boolean;
  onCancelEdit?: () => void;
  attachedFiles?: string[];
  attachedImages?: Array<{ filename: string; url: string | null }>;
  onFilesPicked?: (files: File[]) => void;
  onRemoveFile?: (filename: string) => void;
  onPreviewImage?: (filename: string) => void;
  queuedMessages?: Array<{ id: string; content: string; canSteer: boolean; error?: string | null }>;
  onSteerQueuedMessage?: () => Promise<void>;
  steeringQueuedMessageId?: string | null;
  onUpdateQueuedMessage?: (id: string, content: string) => Promise<void>;
  onDeleteQueuedMessage?: (id: string) => void;
  settingsSlot?: ReactNode;
  headerSlot?: ReactNode;
  onOpenGoal?: () => void;
  toolPermissionDraft?: ToolPermissionDraft;
  getToolPermissionDraft?: () => ToolPermissionDraft;
  onToolPermissionDraftChange?: (draft: ToolPermissionDraft) => void;
  onToolPermissionModeChange?: (mode: ToolPermissionMode) => Promise<void>;
  onValueChange?: (value: string) => void;
  variant?: 'dock' | 'composer' | 'compact';
  conversation?: Conversation;
  onConversationChange?: (conversation: Conversation) => void;
}

export function ChatInput({
  onSend,
  onStop,
  isStreaming,
  canSteer = false,
  disabled,
  conversationId,
  editValue,
  isEditing = false,
  onCancelEdit,
  attachedFiles = [],
  attachedImages = [],
  onFilesPicked,
  onRemoveFile,
  onPreviewImage,
  queuedMessages = [],
  onUpdateQueuedMessage,
  onDeleteQueuedMessage,
  onSteerQueuedMessage,
  steeringQueuedMessageId,
  settingsSlot,
  headerSlot,
  onOpenGoal,
  toolPermissionDraft,
  getToolPermissionDraft,
  onToolPermissionDraftChange,
  onToolPermissionModeChange,
  onValueChange,
  variant = 'dock',
  conversation,
  onConversationChange,
}: Props) {
  const defaultFollowUpMode = useUiPreferencesStore((state) => state.followUpMode);
  const [followUpOverride, setFollowUpOverride] = useState<FollowUpMode | null>(null);
  const followUpMode = canSteer ? followUpOverride ?? defaultFollowUpMode : 'queue';
  useEffect(() => { setFollowUpOverride(null); }, [conversationId]);
  const { openSettings } = useNavigationStore();
  const textareaRef = useRef<HTMLTextAreaElement>(null);
  const fileInputRef = useRef<HTMLInputElement>(null);
  const suggestionItemRefs = useRef<Array<HTMLButtonElement | null>>([]);
  // 输入框文本：编辑态以 editValue 为准，否则恢复该对话已保存的草稿
  const [value, setValue] = useState(() => {
    if (editValue != null) return editValue;
    return getComposerDraft(conversationId ?? NEW_COMPOSER_DRAFT_KEY)?.text ?? '';
  });
  const [modelDialogOpen, setModelDialogOpen] = useState(false);
  const [modelSaving, setModelSaving] = useState(false);
  const [pendingProvider, setPendingProvider] = useState('');
  const [pendingModel, setPendingModel] = useState('');
  const [pendingReasoningEffort, setPendingReasoningEffort] = useState<string | null>(null);
  const [pendingThinkingEnabled, setPendingThinkingEnabled] = useState<boolean | null>(null);
  const [promptDialogOpen, setPromptDialogOpen] = useState(false);
  const [selectedPromptId, setSelectedPromptId] = useState<string | null>(null);
  const [selectedPromptTitle, setSelectedPromptTitle] = useState<string | null>(null);
  const [selectedPromptMode, setSelectedPromptMode] = useState<SystemPromptMode>('override');
  const [editingQueuedMessageId, setEditingQueuedMessageId] = useState<string | null>(null);
  const [queuedEditText, setQueuedEditText] = useState('');
  const [queueExpanded, setQueueExpanded] = useState(false);
  const [slashCommands, setSlashCommands] = useState<SlashCommandInfo[]>(() => slashRegistry.list());
  const [slashHighlightIndex, setSlashHighlightIndex] = useState(0);
  const [slashDismissedForValue, setSlashDismissedForValue] = useState<string | null>(null);
  const [isSending, setIsSending] = useState(false);

  // 上报当前文本：供 MainPage 在切换对话/分支时把输入框内容写回草稿
  useEffect(() => {
    onValueChange?.(value);
  }, [value, onValueChange]);

  const {
    models,
    currentProvider: mainProvider,
    currentModel: mainModel,
    currentReasoningEffort: mainReasoningEffort,
    currentThinkingEnabled: mainThinkingEnabled,
    config,
    loadModels,
    loadConfig,
    loadMetadata,
    getMetadata,
    confirmModelSelection,
  } = useModelStore();
  const currentProvider = conversation ? conversation.provider_id || mainProvider : mainProvider;
  const currentModel = conversation ? conversation.model_id || mainModel : mainModel;
  const currentReasoningEffort = conversation ? conversation.reasoning_effort ?? null : mainReasoningEffort;
  const currentThinkingEnabled = conversation ? conversation.thinking_enabled ?? null : mainThinkingEnabled;

  const { prompts, loadPrompts, loadPrompt } = usePromptStore();
  const currentConversation = useConversationStore((s) => s.currentConversation);
  const treeData = useConversationStore((s) => s.treeData);
  const loadTree = useConversationStore((s) => s.loadTree);
  const updateConversationModel = useConversationStore((s) => s.updateConversationModel);

  // 初始加载（loadConfig 已由 ServerSessionApp 完成）
  useEffect(() => {
    if (variant !== 'compact') void loadPrompts();
  }, [loadPrompts, variant]);

  useEffect(() => {
    if (variant === 'compact') return;
    let cancelled = false;
    slashRegistry.refresh()
      .then((commands) => {
        if (!cancelled) setSlashCommands(commands);
      })
      .catch((err) => {
        console.error('加载斜杠命令失败:', err);
      });
    return () => {
      cancelled = true;
    };
  }, [variant]);

  // 窗口焦点同步配置
  useEffect(() => {
    const onFocus = () => loadConfig();
    window.addEventListener('focus', onFocus);
    return () => window.removeEventListener('focus', onFocus);
  }, [loadConfig]);

  // 已启用的提供商
  const enabledProviders = Object.entries(config?.provider ?? {})
    .filter(([, provider]) => provider.enabled)
    .map(([providerId]) => providerId);

  // 对话框始终只显示未确认的 pending 选择
  const activeDialogProvider = pendingProvider;
  const activeDialogModel = pendingModel;

  // 当对话框中提供商改变时加载模型
  useEffect(() => {
    if (activeDialogProvider && modelDialogOpen) {
      loadModels(activeDialogProvider);
    }
  }, [activeDialogProvider, loadModels, modelDialogOpen]);

  // 自动调整 textarea 高度
  useLayoutEffect(() => {
    if (textareaRef.current) {
      textareaRef.current.style.height = 'auto';
      textareaRef.current.style.height = `${Math.min(textareaRef.current.scrollHeight, 200)}px`;
    }
  }, [value]);

  const deferredValue = useDeferredValue(value);
  const referNodeCompletionState = useMemo(() => getReferNodeCompletionState(deferredValue), [deferredValue]);

  useEffect(() => {
    if (variant === 'compact' || !conversationId || !referNodeCompletionState.active) return;
    loadTree(conversationId).catch((err) => {
      console.error('加载节点建议失败:', err);
    });
  }, [variant, conversationId, currentConversation?.current_node_id, referNodeCompletionState.active, loadTree]);

  const [permissionUpdating, setPermissionUpdating] = useState(false);
  const handlePermissionSelect = async (mode: ToolPermissionMode) => {
    if (permissionUpdating) return;
    setPermissionUpdating(true);
    try {
      if (onToolPermissionModeChange) await onToolPermissionModeChange(mode);
      else onToolPermissionDraftChange!(selectToolPermissionMode(getToolPermissionDraft!(), mode));
    } finally {
      setPermissionUpdating(false);
    }
  };

  const handleSend = async () => {
    if (isSending || !value.trim() || (disabled && !isStreaming)) return;
    if (variant === 'compact' && isStreaming && !conversation?.supervised) return;
    const draftAtSend = getToolPermissionDraft?.();
    const pendingToolPermissionMode = draftAtSend ? getPendingToolPermissionMode(draftAtSend) : undefined;
    const message = value;
    setIsSending(true);
    try {
      await onSend(
        message,
        currentModel || undefined,
        currentProvider || undefined,
        pendingToolPermissionMode,
        selectedPromptId,
        selectedPromptId ? selectedPromptMode : undefined,
        followUpMode,
      );
      setFollowUpOverride(null);
      setValue('');
      if (getToolPermissionDraft && !(isStreaming && followUpMode === 'steer' && !slashRegistry.match(message))) {
        onToolPermissionDraftChange!(markToolPermissionModeSent(getToolPermissionDraft(), pendingToolPermissionMode));
      }
    } catch (error) {
      toast.error(getApiErrorMessage(error, '发送失败'));
    } finally {
      setIsSending(false);
    }
  };

  const handleCancelEdit = () => {
    setValue('');
    onCancelEdit?.();
  };

  const handleFilePick = () => { fileInputRef.current?.click(); };

  const handleFileChange = (e: React.ChangeEvent<HTMLInputElement>) => {
    const files = e.target.files;
    if (files && files.length > 0) onFilesPicked?.(Array.from(files));
    e.target.value = '';
  };

  // 打开模型对话框：将当前值复制到 pending（含推理设置）
  const handleOpenModelDialog = () => {
    setPendingProvider(currentProvider || '');
    setPendingModel(currentModel || '');
    setPendingReasoningEffort(currentReasoningEffort);
    setPendingThinkingEnabled(currentThinkingEnabled);
    if (currentProvider) loadMetadata(currentProvider);
    setModelDialogOpen(true);
  };

  // 按所选模型的元数据推导默认推理设置
  const applyDefaultsForModel = (provider: string, model: string) => {
    const meta = getMetadata(provider, model);
    const effortDefault = meta?.reasoning_effort?.default ?? null;
    const thinkingDefault = meta?.thinking?.toggleable
      ? (meta.thinking.default_enabled ?? false)
      : null;
    setPendingReasoningEffort(effortDefault);
    setPendingThinkingEnabled(thinkingDefault);
  };

  // 对话框中切换提供商
  const handleDialogProviderChange = (provider: string) => {
    const hidden = new Set(config?.provider?.[provider]?.hidden_models || []);
    const firstModel = (config?.provider?.[provider]?.models || [])
      .find((model) => !hidden.has(model)) || '';
    setPendingProvider(provider);
    setPendingModel(firstModel);
    setPendingReasoningEffort(null);
    setPendingThinkingEnabled(null);
    loadMetadata(provider);
  };

  // 对话框中切换模型：按新模型重置 pending 推理选择
  const handleDialogModelChange = (model: string) => {
    setPendingModel(model);
    if (activeDialogProvider) applyDefaultsForModel(activeDialogProvider, model);
  };

  // 确认模型选择：保存到后端（含推理设置）
  const handleConfirmModel = async () => {
    if (!pendingProvider || !pendingModel || !dialogModels.includes(pendingModel)) return;
    setModelSaving(true);
    try {
      const targetConversation = conversation ?? currentConversation;
      if (targetConversation) {
        await updateConversationModel(
          targetConversation.id,
          pendingModel,
          pendingProvider,
          pendingReasoningEffort,
          pendingThinkingEnabled,
        );
      }
      if (conversation) {
        onConversationChange!({
          ...conversation,
          model_id: pendingModel,
          provider_id: pendingProvider,
          reasoning_effort: pendingReasoningEffort,
          thinking_enabled: pendingThinkingEnabled,
        });
      } else {
        confirmModelSelection(pendingProvider, pendingModel, pendingReasoningEffort, pendingThinkingEnabled);
      }
      setModelDialogOpen(false);
    } catch (err) {
      toast.error(err instanceof Error ? err.message : '保存模型设置失败');
    } finally {
      setModelSaving(false);
    }
  };

  // 取消模型选择
  const handleCancelModel = () => {
    setModelDialogOpen(false);
  };

  const handlePromptSelect = async (promptId: string, promptTitle: string) => {
    if (selectedPromptId === promptId) {
      setSelectedPromptId(null);
      setSelectedPromptTitle(null);
      setSelectedPromptMode('override');
    } else {
      setSelectedPromptId(promptId);
      setSelectedPromptTitle(promptTitle);
      setSelectedPromptMode('override');
      await loadPrompt(promptId);
    }
  };

  const clearSelectedPrompt = () => {
    setSelectedPromptId(null);
    setSelectedPromptTitle(null);
    setSelectedPromptMode('override');
  };

  const getProviderDisplayName = (provider: string): string => {
    return config?.provider?.[provider]?.name || provider;
  };

  const isCurrentProxy = currentProvider ? config?.provider?.[currentProvider]?.source === 'reverse_proxy' : false;
  const isDialogProxy = activeDialogProvider ? config?.provider?.[activeDialogProvider]?.source === 'reverse_proxy' : false;

  const hiddenModels = activeDialogProvider ? (config?.provider?.[activeDialogProvider]?.hidden_models || []) : [];
  const dialogModels = (activeDialogProvider ? models[activeDialogProvider] || [] : []).filter(m => !hiddenModels.includes(m));
  const inputDisabled = disabled && !isStreaming;
  const sendDisabled = !value.trim() || (disabled && !isStreaming) || isSending;
  const referNodeCandidates = useMemo(
    () => (referNodeCompletionState.active ? getReferNodeCompletionCandidates(deferredValue, treeData) : []),
    [referNodeCompletionState, deferredValue, treeData],
  );
  const slashCandidates = useMemo(
    () => (referNodeCompletionState.active ? [] : getSlashCompletionCandidates(deferredValue, slashCommands)),
    [referNodeCompletionState, deferredValue, slashCommands],
  );
  const suggestionItems: SuggestionItem[] = [
    ...slashCandidates.map((command) => ({ kind: 'slash' as const, key: `slash:${command.name}`, command })),
    ...referNodeCandidates.map((node) => ({ kind: 'node' as const, key: `node:${node.id}`, node })),
  ];
  const supervised = Boolean((conversation ?? currentConversation)?.supervised || toolPermissionDraft?.mode === 'supervised');
  const modelRole = supervised ? variant === 'compact' || !conversationId ? '监督者' : '执行者' : null;
  const modelSelectionLabel = modelRole ? `选择${modelRole}模型` : variant === 'compact' ? '选择侧边对话模型' : '选择模型';
  const suggestionOpen = !supervised && variant !== 'compact' && suggestionItems.length > 0 && slashDismissedForValue !== value;
  const highlightedSuggestion = suggestionOpen
    ? suggestionItems[Math.min(slashHighlightIndex, suggestionItems.length - 1)]
    : null;
  const currentPermissionLabel = supervised ? '监督执行（实验）' : TOOL_PERMISSION_MODE_OPTIONS
    .find((option) => option.value === toolPermissionDraft?.mode)?.label ?? toolPermissionDraft?.mode;
  const sendLabel = supervised ? '发送给监督者' : variant === 'compact'
    ? '发送侧边问题'
    : isStreaming
      ? followUpMode === 'steer' && !slashRegistry.match(value) ? '引导当前任务' : '加入发送队列'
      : '发送消息';

  // 所选模型的元数据 → 决定是否渲染推理强度/思考开关控件
  const activeMeta = getMetadata(activeDialogProvider, activeDialogModel);
  const effortSpec = activeMeta?.reasoning_effort;
  const thinkingSpec = activeMeta?.thinking;

  useEffect(() => {
    if (!suggestionOpen) return;
    const index = Math.min(slashHighlightIndex, Math.max(0, suggestionItems.length - 1));
    suggestionItemRefs.current[index]?.scrollIntoView({ block: 'nearest' });
  }, [slashHighlightIndex, suggestionItems.length, suggestionOpen]);

  const completeSlashCommand = (command: SlashCommandInfo) => {
    const nextValue = applySlashCommandCompletion(value, command);
    setValue(nextValue);
    setSlashHighlightIndex(0);
    setSlashDismissedForValue(command.name === 'refer' ? null : nextValue);
    requestAnimationFrame(() => {
      textareaRef.current?.focus();
      const length = nextValue.length;
      textareaRef.current?.setSelectionRange(length, length);
    });
  };

  const completeSuggestion = (item: SuggestionItem) => {
    if (item.kind === 'slash') {
      completeSlashCommand(item.command);
      return;
    }
    const nextValue = applyReferNodeCompletion(value, item.node);
    setValue(nextValue);
    setSlashHighlightIndex(0);
    setSlashDismissedForValue(null);
    requestAnimationFrame(() => {
      textareaRef.current?.focus();
      const length = nextValue.length;
      textareaRef.current?.setSelectionRange(length, length);
    });
  };

  return (
    <div className="relative w-full">
      {suggestionOpen && (
        <div
          className="absolute left-0 right-0 z-50 px-1"
          style={{ bottom: 'calc(100% + 8px)' }}
        >
          <div
            className="max-h-[320px] overflow-y-auto rounded-xl custom-scrollbar"
            style={{
              border: '0.5px solid var(--border)',
              background: 'color-mix(in srgb, var(--bg-input) 96%, var(--bg-button-tertiary-hover))',
              boxShadow: 'var(--shadow-xl), var(--highlight-top)',
              backdropFilter: 'blur(12px)',
            }}
          >
            {suggestionItems.map((item, index) => {
              const highlighted = index === Math.min(slashHighlightIndex, suggestionItems.length - 1);
              if (item.kind === 'node') {
                const node = item.node;
                return (
                  <button
                    ref={(element) => {
                      suggestionItemRefs.current[index] = element;
                    }}
                    key={item.key}
                    type="button"
                    className="flex min-h-[64px] w-full items-start gap-3 border-0 px-3 py-2 text-left text-xs transition-colors"
                    style={{
                      background: highlighted ? 'var(--accent-soft)' : 'transparent',
                      color: 'var(--fg-secondary)',
                    }}
                    onMouseDown={(e) => {
                      e.preventDefault();
                      completeSuggestion(item);
                    }}
                    onMouseEnter={() => setSlashHighlightIndex(index)}
                  >
                    <span
                      className="mt-0.5 shrink-0 rounded-sm px-1.5 py-0.5 font-mono text-[10px]"
                      style={{
                        background: highlighted
                          ? 'color-mix(in srgb, var(--icon-accent) 16%, transparent)'
                          : 'var(--bg-button-tertiary-hover)',
                        color: highlighted ? 'var(--icon-accent)' : 'var(--fg-85)',
                      }}
                    >
                      node
                    </span>
                    <span className="min-w-0 flex-1">
                      <span className="flex min-w-0 items-center gap-1.5">
                        <span
                          className="truncate font-mono text-[11px]"
                          style={{ color: highlighted ? 'var(--icon-accent)' : 'var(--fg-85)' }}
                        >
                          {node.insertText}
                        </span>
                        {node.isCurrent && (
                          <span className="shrink-0 rounded-full px-1.5 py-0.5 text-[10px]" style={{ background: 'var(--accent-soft)', color: 'var(--icon-accent)' }}>
                            当前
                          </span>
                        )}
                        {!node.isCurrent && node.isOnCurrentBranch && (
                          <span className="shrink-0 rounded-full px-1.5 py-0.5 text-[10px]" style={{ background: 'var(--bg-button-tertiary-hover)', color: 'var(--fg-tertiary)' }}>
                            本分支
                          </span>
                        )}
                        {node.hasPruneSummary && (
                          <span className="shrink-0 rounded-full px-1.5 py-0.5 text-[10px]" style={{ background: 'var(--bg-button-tertiary-hover)', color: 'var(--fg-tertiary)' }}>
                            摘要
                          </span>
                        )}
                      </span>
                      <span className="mt-1 block truncate" style={{ color: 'var(--fg-secondary)' }}>
                        {node.userPreview || '无用户消息预览'}
                      </span>
                      <span className="mt-0.5 block truncate text-[11px]" style={{ color: 'var(--fg-tertiary)' }}>
                        {node.assistantPreview || node.modelId || '无助手回复预览'}
                      </span>
                    </span>
                  </button>
                );
              }
              const command = item.command;
              return (
                <button
                  ref={(element) => {
                    suggestionItemRefs.current[index] = element;
                  }}
                  key={item.key}
                  type="button"
                  className="flex h-11 w-full items-center gap-3 border-0 px-3 text-left text-xs transition-colors"
                  style={{
                    background: highlighted ? 'var(--accent-soft)' : 'transparent',
                    color: 'var(--fg-secondary)',
                  }}
                  onMouseDown={(e) => {
                    e.preventDefault();
                    completeSuggestion(item);
                  }}
                  onMouseEnter={() => setSlashHighlightIndex(index)}
                >
                  <span
                    className="shrink-0 font-medium"
                    style={{ color: highlighted ? 'var(--icon-accent)' : 'var(--fg-85)' }}
                  >
                    /{command.name}
                  </span>
                  <span className="min-w-0 flex-1 truncate" style={{ color: 'var(--fg-tertiary)' }}>
                    {command.description}
                  </span>
                  {!command.blocks_main_thread && (
                    <span
                      className="shrink-0 rounded-full px-2 py-0.5"
                      style={{
                        background: 'color-mix(in srgb, var(--icon-accent) 14%, transparent)',
                        color: 'var(--icon-accent)',
                      }}
                    >
                      {command.dispatch_kind === 'local_ui' ? '控制' : '后台'}
                    </span>
                  )}
                </button>
              );
            })}
          </div>
        </div>
      )}
      <div
        className={cn(
          'chat-input-shell flex flex-col overflow-hidden',
          variant === 'compact' && 'chat-input-compact',
        )}
      >
        {headerSlot}
        {queuedMessages.length > 0 && (
          <div className="flex max-h-[min(200px,25vh)] flex-col gap-1.5 px-3 pt-2 pb-1">
            <Button type="button" variant="ghost" className="h-7 w-full min-w-0 justify-start gap-2 px-2 text-xs"
              aria-label={queueExpanded ? '收起排队消息' : '展开排队消息'} aria-expanded={queueExpanded}
              onClick={() => setQueueExpanded(!queueExpanded)}>
              <ChevronDown className={cn('h-3.5 w-3.5 transition-transform', !queueExpanded && '-rotate-90')} />
              <span className="shrink-0">排队 {queuedMessages.length} 条</span>
              {!queueExpanded && <span className="min-w-0 flex-1 truncate text-left font-normal"
                style={{ color: queuedMessages[0].error ? 'var(--destructive)' : 'var(--fg-tertiary)' }}>
                {queuedMessages[0].error || queuedMessages[0].content}
              </span>}
            </Button>
            {queueExpanded && <div className="flex min-h-0 flex-col gap-1.5 overflow-y-auto custom-scrollbar">
              {queuedMessages.map((message, index) => {
                const isEditing = editingQueuedMessageId === message.id;
                return (
                  <div
                    key={message.id}
                    className="flex shrink-0 items-start gap-2 rounded-xl px-2.5 py-2 text-xs"
                    style={{
                      background: 'color-mix(in srgb, var(--accent-soft) 54%, transparent)',
                      border: '0.5px solid color-mix(in srgb, var(--icon-accent) 28%, transparent)',
                      color: 'var(--fg-secondary)',
                    }}
                  >
                    <span className="shrink-0 pt-0.5 font-medium" style={{ color: 'var(--icon-accent)' }}>
                      排队 {index + 1}
                    </span>
                    {isEditing ? (
                      <textarea
                        className="min-h-7 min-w-0 flex-1 resize-none border-0 bg-transparent p-0 outline-none"
                        style={{ color: 'var(--fg-85)', fontFamily: 'var(--font-sans)' }}
                        value={queuedEditText}
                        onChange={(e) => setQueuedEditText(e.target.value)}
                        disabled={steeringQueuedMessageId === message.id}
                        autoFocus
                      />
                    ) : (
                      <span className="min-w-0 flex-1 leading-5">
                        <TextTooltip content={message.content}>
                          <span className="block truncate">{message.content}</span>
                        </TextTooltip>
                        {message.error && <TextTooltip content={message.error}>
                          <span className="mt-1 block truncate" role="alert" style={{ color: 'var(--destructive)' }}>{message.error}</span>
                        </TextTooltip>}
                      </span>
                    )}
                    {index === 0 && message.canSteer && onSteerQueuedMessage && (
                      <button
                        type="button"
                        className="queue-steer-btn shrink-0 rounded-md px-2 py-1 cursor-pointer disabled:opacity-50"
                        disabled={Boolean(steeringQueuedMessageId) || isEditing || !message.content.trim()}
                        onClick={() => { void onSteerQueuedMessage(); }}
                        aria-label="将队头消息用于引导当前任务"
                      >
                        {steeringQueuedMessageId === message.id ? '发送中' : '引导'}
                      </button>
                    )}
                    {onUpdateQueuedMessage && <TextTooltip content={isEditing ? '完成编辑' : '编辑'}>
                      <button
                        type="button"
                        className="hover-row mt-0.5 flex h-5 w-5 shrink-0 items-center justify-center rounded-full border-0 bg-transparent p-0 cursor-pointer"
                        style={{ color: 'var(--fg-tertiary)' }}
                        onClick={async () => {
                          if (isEditing) {
                            if (!queuedEditText.trim()) return;
                            await onUpdateQueuedMessage?.(message.id, queuedEditText);
                            setEditingQueuedMessageId(null);
                          } else {
                            setQueuedEditText(message.content);
                            setEditingQueuedMessageId(message.id);
                          }
                        }}
                        aria-label={`${isEditing ? '完成编辑' : '编辑'}排队消息 ${index + 1}`}
                        disabled={steeringQueuedMessageId === message.id}
                      >
                        {isEditing ? <Check className="h-3.5 w-3.5" /> : <Pencil className="h-3.5 w-3.5" />}
                      </button>
                    </TextTooltip>}
                    {onDeleteQueuedMessage && <TextTooltip content="删除">
                      <button
                        type="button"
                        className="hover-row mt-0.5 flex h-5 w-5 shrink-0 items-center justify-center rounded-full border-0 bg-transparent p-0 cursor-pointer"
                        style={{ color: 'var(--fg-tertiary)' }}
                        onClick={() => {
                          if (editingQueuedMessageId === message.id) setEditingQueuedMessageId(null);
                          onDeleteQueuedMessage?.(message.id);
                        }}
                        aria-label={`删除排队消息 ${index + 1}`}
                        disabled={steeringQueuedMessageId === message.id}
                      >
                        <Trash2 className="h-3.5 w-3.5" />
                      </button>
                    </TextTooltip>}
                  </div>
                );
              })}
            </div>}
          </div>
        )}
        {isEditing && (
          <div
            className="mx-3 mt-2 flex items-center justify-between gap-2 rounded-md px-2.5 py-1.5 text-xs"
            style={{
              background: 'var(--accent-soft)',
              color: 'var(--icon-accent)',
              border: '0.5px solid color-mix(in srgb, var(--icon-accent) 38%, transparent)',
            }}
          >
            <span className="min-w-0 truncate">编辑中</span>
            <TextTooltip content="取消编辑">
              <button
                type="button"
                className="hover-row flex h-5 w-5 shrink-0 items-center justify-center rounded-full border-0 bg-transparent p-0 cursor-pointer"
                style={{ color: 'var(--icon-accent)' }}
                onClick={handleCancelEdit}
                aria-label="取消编辑"
              >
                <X className="h-3.5 w-3.5" />
              </button>
            </TextTooltip>
          </div>
        )}
        {(attachedFiles.length > 0 || attachedImages.length > 0) && (
          <div className="flex flex-wrap gap-1.5 px-3 pt-2 pb-1">
            {attachedImages.map((image) => (
              <span
                key={image.filename}
                className="relative inline-flex h-14 w-14 overflow-hidden rounded-md"
                style={{ border: '0.5px solid var(--border)', background: 'var(--bg-button-tertiary-hover)' }}
              >
                <TextTooltip content={image.filename}>
                  <button
                    type="button"
                    className="h-full w-full cursor-zoom-in p-0 border-0 bg-transparent"
                    onClick={() => onPreviewImage?.(image.filename)}
                  >
                    {image.url ? (
                      <img
                        src={image.url}
                        alt={image.filename}
                        className="h-full w-full object-cover"
                      />
                    ) : (
                      <span className="flex h-full w-full items-center justify-center">
                        <Loader2 className="h-4 w-4 animate-spin" />
                      </span>
                    )}
                  </button>
                </TextTooltip>
                <button
                  type="button"
                  className="absolute right-0.5 top-0.5 flex h-4 w-4 items-center justify-center rounded-full border-0 p-0 cursor-pointer"
                  style={{ background: 'rgba(0,0,0,0.58)', color: 'white' }}
                  onClick={() => onRemoveFile?.(image.filename)}
                  aria-label={`移除 ${image.filename}`}
                >
                  <X className="h-3 w-3" />
                </button>
              </span>
            ))}
            {attachedFiles.map((fname) => (
              <span
                key={fname}
                className="inline-flex items-center gap-1 px-2 py-0.5 rounded-md text-xs"
                style={{ background: 'var(--accent-soft)', color: 'var(--icon-accent)' }}
              >
                <FileText className="h-3 w-3" />
                <span className="max-w-[140px] truncate">{fname}</span>
                <button
                  className="chip-remove ml-0.5 cursor-pointer bg-transparent border-none p-0"
                  onClick={() => onRemoveFile?.(fname)}
                >
                  <X className="h-3 w-3" />
                </button>
              </span>
            ))}
          </div>
        )}
        <textarea
          ref={textareaRef}
          className="chat-input-textarea w-full max-h-[200px] border-none outline-none resize-none leading-normal bg-transparent"
          style={{
            fontSize: 'var(--codex-chat-font-size)',
            color: 'var(--fg-85)',
            fontFamily: 'var(--font-sans)',
          }}
          value={value}
          onChange={(e) => {
            setValue(e.target.value);
            setSlashHighlightIndex(0);
            if (slashDismissedForValue && slashDismissedForValue !== e.target.value) {
              setSlashDismissedForValue(null);
            }
          }}
          autoFocus={variant !== 'compact'}
          aria-label={variant === 'compact' ? supervised ? '向监督者发送消息' : '向侧边助手提问' : '消息输入框'}
          onKeyDown={(e) => {
            if (e.key === 'Enter' && e.nativeEvent.isComposing) return;
            if (suggestionOpen) {
              if (e.key === 'ArrowDown') {
                e.preventDefault();
                setSlashHighlightIndex((index) => (index + 1) % suggestionItems.length);
                return;
              }
              if (e.key === 'ArrowUp') {
                e.preventDefault();
                setSlashHighlightIndex((index) => (index - 1 + suggestionItems.length) % suggestionItems.length);
                return;
              }
              if (e.key === 'Tab' && highlightedSuggestion) {
                e.preventDefault();
                completeSuggestion(highlightedSuggestion);
                return;
              }
              if (e.key === 'Escape') {
                e.preventDefault();
                setSlashDismissedForValue(value);
                return;
              }
            }
            if (e.key === 'Enter') {
              if (e.ctrlKey || e.shiftKey) {
                e.preventDefault();
                const el = e.currentTarget;
                const start = el.selectionStart ?? value.length;
                const end = el.selectionEnd ?? start;
                const nextValue = value.slice(0, start) + '\n' + value.slice(end);
                setValue(nextValue);
                setSlashHighlightIndex(0);
                requestAnimationFrame(() => {
                  el.focus();
                  const position = start + 1;
                  el.setSelectionRange(position, position);
                });
                return;
              }
              if (!e.ctrlKey && !e.shiftKey) {
                e.preventDefault();
                void handleSend();
              }
            }
          }}
          disabled={inputDisabled}
          placeholder={supervised ? '向监督者提出任务、补充要求或调整方向…' : variant === 'compact' ? '向侧边助手提问…' : variant === 'composer' ? '随心输入' : '按 Enter 发送，Ctrl+Enter 换行'}
          rows={2}
        />
        <div className="chat-input-toolbar">
          {variant !== 'compact' && <div className="chat-input-toolbar-start">
            <input
              ref={fileInputRef}
              type="file"
              multiple
              className="hidden"
              onChange={handleFileChange}
            />
            <TextTooltip content="上传文件">
              <Button
                variant="ghost"
                size="sm"
                className="h-8 w-8 rounded-full p-0"
                onClick={handleFilePick}
                aria-label="上传文件"
              >
                <Plus className="size-5" />
              </Button>
            </TextTooltip>
            {settingsSlot}
            <DropdownMenu>
              <DropdownMenuTrigger asChild>
                <button
                  type="button"
                  className="composer-chip composer-permission flex h-8 items-center gap-1.5 rounded-full px-2 text-xs cursor-pointer"
                  aria-label={`工具权限：${currentPermissionLabel}`}
                  disabled={permissionUpdating || Boolean(currentConversation?.supervised)}
                  aria-busy={permissionUpdating}
                >
                  {currentPermissionLabel}
                </button>
              </DropdownMenuTrigger>
              <DropdownMenuContent align="start" className="w-64">
                <DropdownMenuRadioGroup
                  value={toolPermissionDraft!.mode}
                  onValueChange={(value) => { void handlePermissionSelect(value as ToolPermissionMode); }}
                >
                  {TOOL_PERMISSION_MODE_OPTIONS.filter(option => option.value !== 'supervised' || !conversationId).map((option) => (
                    <DropdownMenuRadioItem key={option.value} value={option.value}>
                      <span>{option.label}{option.value === 'supervised' && <span className="mt-0.5 block text-xs" style={{ color: 'var(--fg-tertiary)' }}>首次发送后锁定模式，禁用分支</span>}</span>
                    </DropdownMenuRadioItem>
                  ))}
                </DropdownMenuRadioGroup>
              </DropdownMenuContent>
            </DropdownMenu>

            {/* 提示词选择按钮 */}
            {selectedPromptTitle ? (
              <div className="flex items-center gap-1 px-2 py-0.5 rounded-full text-xs max-w-[260px]"
                   style={{ background: 'var(--accent-soft)', color: 'var(--icon-accent)' }}>
                <TextTooltip content="更换提示词">
                  <button
                    className="truncate bg-transparent border-none p-0 text-xs cursor-pointer hover:opacity-70"
                    style={{ color: 'var(--icon-accent)' }}
                    onClick={() => setPromptDialogOpen(true)}
                  >
                    {selectedPromptTitle}
                  </button>
                </TextTooltip>
                <span
                  className="rounded-full px-1.5 py-0.5"
                  style={{ background: 'var(--bg-surface)', color: 'var(--fg-secondary)' }}
                >
                  {selectedPromptMode === 'override' ? '替换' : '追加'}
                </span>
                <button
                  className="ml-0.5 hover:opacity-70 cursor-pointer bg-transparent border-none p-0"
                  style={{ color: 'var(--icon-accent)' }}
                  onClick={clearSelectedPrompt}
                >
                  <X className="h-3 w-3" />
                </button>
              </div>
            ) : (
              <button
                className="composer-chip flex items-center gap-1 text-xs font-normal h-7 px-2 rounded-full cursor-pointer"
                onClick={() => setPromptDialogOpen(true)}
              >
                提示词
              </button>
            )}
            {onOpenGoal && !supervised && <button type="button"
              className="composer-chip flex h-7 shrink-0 items-center gap-1.5 rounded-full px-2 text-xs font-normal cursor-pointer"
              onClick={onOpenGoal} aria-label="设置目标">
              <svg className="h-4 w-4 shrink-0" viewBox="0 0 24 24" fill="none" stroke="currentColor"
                strokeWidth="1.75" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
                <path d="M20.2 10A9 9 0 1 1 14 3.2" />
                <path d="M16.8 11A5 5 0 1 1 13 7.1" />
                <path d="m12 12 9-9m-5 0h5v5" />
              </svg>
              目标
            </button>}
          </div>}

          <div className="chat-input-toolbar-end">
            <button
              type="button"
              className="composer-chip composer-model flex h-8 min-w-0 items-center gap-1.5 rounded-full px-2 text-xs cursor-pointer"
              onClick={handleOpenModelDialog}
              disabled={disabled && !isStreaming}
              aria-label={modelSelectionLabel}
            >
              {isCurrentProxy && <Share2 className="h-4 w-4 shrink-0" />}
              {modelRole && <span className="shrink-0" style={{ color: 'var(--fg-tertiary)' }}>{modelRole}</span>}
              <span className="truncate">{currentModel || '选择模型'}</span>
              {isCurrentProxy && <span className="shrink-0" style={{ color: 'var(--icon-accent)' }}>代理</span>}
              {currentReasoningEffort && <span className="shrink-0" style={{ color: 'var(--fg-tertiary)' }}>{currentReasoningEffort}</span>}
              <ChevronDown className="h-3 w-3 shrink-0" style={{ color: 'var(--fg-tertiary)' }} />
            </button>
            {/* 发送/终止按钮 */}
            {variant !== 'compact' && isStreaming && canSteer && !slashRegistry.match(value) && (
              <DropdownMenu>
                <DropdownMenuTrigger asChild>
                  <button type="button" className="hover-row flex items-center gap-1 rounded-md px-2 py-1 text-xs cursor-pointer"
                    style={{ color: 'var(--fg-secondary)' }} aria-label="本次发送方式">
                    {followUpMode === 'steer' ? '引导' : '排队'}<ChevronDown className="h-3 w-3" />
                  </button>
                </DropdownMenuTrigger>
                <DropdownMenuContent align="end">
                  <DropdownMenuRadioGroup value={followUpMode} onValueChange={(mode) => setFollowUpOverride(mode as FollowUpMode)}>
                    <DropdownMenuRadioItem value="steer">引导当前任务</DropdownMenuRadioItem>
                    <DropdownMenuRadioItem value="queue">排队下一轮</DropdownMenuRadioItem>
                  </DropdownMenuRadioGroup>
                </DropdownMenuContent>
              </DropdownMenu>
            )}
            {onStop && ((variant === 'compact' && !supervised) || !value.trim()) ? (
              <TextTooltip content="终止生成">
                <button
                  type="button"
                  className="composer-stop h-9 w-9 shrink-0 rounded-full flex items-center justify-center cursor-pointer"
                  style={{
                    background: 'var(--accent-red)',
                    color: '#fff',
                    border: 'none',
                  }}
                  onClick={onStop}
                  aria-label="终止生成"
                >
                  <Square className="h-3 w-3 fill-current" />
                </button>
              </TextTooltip>
            ) : (
              <TextTooltip content={sendLabel}>
                <button
                  type="button"
                  className="composer-send h-9 w-9 shrink-0 rounded-full flex items-center justify-center cursor-pointer"
                  onClick={handleSend}
                  disabled={sendDisabled}
                  aria-label={sendLabel}
                >
                  {isSending ? (
                    <Loader2 className="h-4 w-4 animate-spin" />
                  ) : (
                    <ArrowUp className="h-5 w-5" />
                  )}
                </button>
              </TextTooltip>
            )}
          </div>
        </div>
      </div>

      {/* 模型选择对话框 */}
      <Dialog open={modelDialogOpen} onOpenChange={(open) => { if (!open) handleCancelModel(); }}>
        <DialogContent className="flex flex-col" style={{ width: 'min(560px, 92%)', height: 'min(420px, 88%)', borderRadius: 'var(--radius-2xl)' }} showCloseButton={false}>
          <DialogHeader>
            <DialogTitle>{modelSelectionLabel}</DialogTitle>
          </DialogHeader>
          <div className="flex gap-6 flex-1 min-h-0">
            {/* 提供商选择 - 左侧 */}
            <div className="flex flex-col gap-1 min-w-[120px] flex-1 overflow-y-auto pr-3 custom-scrollbar min-h-0" style={{ borderRight: '0.5px solid var(--border)' }}>
              <span className="font-semibold text-sm" style={{ color: 'var(--fg-tertiary)' }}>提供商</span>
              {enabledProviders.map((provider) => {
                const isReverseProxy = config?.provider?.[provider]?.source === 'reverse_proxy';
                const active = activeDialogProvider === provider;
                return (
                  <button
                    key={provider}
                    type="button"
                    className={cn('hover-row flex w-full items-center gap-2 rounded-lg px-2 py-1.5 text-left text-sm', active && 'is-active')}
                    onClick={() => handleDialogProviderChange(provider)}
                    aria-pressed={active}
                  >
                    <span className="min-w-0 flex-1 truncate">{getProviderDisplayName(provider)}</span>
                    {isReverseProxy && (
                      <span className="shrink-0 rounded-full px-1.5 py-0.5 text-xs" style={{ background: 'color-mix(in srgb, var(--icon-accent) 15%, transparent)', color: 'var(--icon-accent)' }}>
                        代理
                      </span>
                    )}
                    {active && <Check className="h-4 w-4 shrink-0" style={{ color: 'var(--icon-accent)' }} />}
                  </button>
                );
              })}
              {enabledProviders.length === 0 && (
                <span className="px-2 py-1 text-xs" style={{ color: 'var(--fg-tertiary)' }}>
                  暂无已启用的提供商
                </span>
              )}
            </div>

            {/* 模型选择 - 右侧 */}
            <div className="flex flex-col gap-1 flex-1 overflow-y-auto custom-scrollbar min-h-0">
              <span className="font-semibold text-sm" style={{ color: 'var(--fg-tertiary)' }}>模型</span>
              {dialogModels.map((model) => {
                const active = activeDialogModel === model;
                return (
                  <button
                    key={model}
                    type="button"
                    className={cn('hover-row flex w-full items-center gap-2 rounded-lg px-2 py-1.5 text-left text-sm', active && 'is-active')}
                    onClick={() => handleDialogModelChange(model)}
                    aria-pressed={active}
                  >
                    {isDialogProxy && <Share2 className="h-3 w-3 shrink-0" style={{ color: 'var(--icon-accent)' }} />}
                    <span className={cn('min-w-0 flex-1 truncate', isDialogProxy && 'text-[var(--icon-accent)]')}>{model}</span>
                    {active && <Check className="h-4 w-4 shrink-0" style={{ color: 'var(--icon-accent)' }} />}
                  </button>
                );
              })}
              {dialogModels.length === 0 && (
                <span className="px-2 py-1 text-xs" style={{ color: 'var(--fg-tertiary)' }}>
                  请先选择提供商
                </span>
              )}
            </div>
          </div>

          {/* 推理设置：仅当所选模型元数据声明支持时渲染 */}
          {(effortSpec || thinkingSpec?.toggleable) && (
            <div className="flex flex-col gap-3 pt-3" style={{ borderTop: '0.5px solid var(--border)' }}>
              {thinkingSpec?.toggleable && (
                <div className="flex items-center justify-between">
                  <Label htmlFor="thinking-switch" className="text-sm cursor-pointer" style={{ color: 'var(--fg-secondary)' }}>
                    思考模式
                  </Label>
                  <Switch
                    id="thinking-switch"
                    checked={!!pendingThinkingEnabled}
                    onCheckedChange={(checked) => setPendingThinkingEnabled(checked)}
                  />
                </div>
              )}
              {effortSpec && effortSpec.levels?.length > 0 && (
                <div className="flex flex-col gap-2">
                  <span className="text-sm" style={{ color: 'var(--fg-secondary)' }}>推理强度</span>
                  <div className="flex flex-wrap gap-1.5">
                    {effortSpec.levels.map((level) => {
                      const active = pendingReasoningEffort === level;
                      return (
                        <button
                          key={level}
                          className="px-2.5 py-1 rounded-full text-xs cursor-pointer transition-colors"
                          style={{
                            background: active ? 'var(--accent-soft)' : 'transparent',
                            color: active ? 'var(--icon-accent)' : 'var(--fg-tertiary)',
                            border: `0.5px solid ${active ? 'var(--icon-accent)' : 'var(--border)'}`,
                          }}
                          onClick={() => setPendingReasoningEffort(active ? null : level)}
                        >
                          {level}
                        </button>
                      );
                    })}
                  </div>
                </div>
              )}
            </div>
          )}

          <DialogFooter>
            <Button
              variant="ghost"
              size="sm"
              onClick={() => {
                handleCancelModel();
                openSettings('providers');
              }}
            >
              <Settings className="h-4 w-4 mr-1" />
              设置
            </Button>
            <Button variant="outline" onClick={handleCancelModel}>
              取消
            </Button>
            <Button
              onClick={handleConfirmModel}
              disabled={modelSaving || !activeDialogProvider || !activeDialogModel || !dialogModels.includes(activeDialogModel)}
            >
              确定
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      {/* 提示词选择对话框 */}
      <Dialog open={promptDialogOpen} onOpenChange={setPromptDialogOpen}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>选择提示词</DialogTitle>
          </DialogHeader>
          <div className="flex flex-col gap-1 max-h-[300px] overflow-y-auto custom-scrollbar">
            {prompts.length > 0 ? (
              prompts.map((prompt) => (
                <div
                  key={prompt.id}
                  className={cn(
                    'hover-row flex justify-between items-center p-2 rounded-lg cursor-pointer',
                    selectedPromptId === prompt.id && 'is-active',
                  )}
                  onClick={() => handlePromptSelect(prompt.id, prompt.title)}
                >
                  <span className="text-sm">{prompt.title}</span>
                  {selectedPromptId === prompt.id && (
                    <span className="text-xs" style={{ color: 'var(--icon-accent)' }}>已选择</span>
                  )}
                </div>
              ))
            ) : (
              <span className="text-xs text-muted-foreground">
                暂无提示词，请先在提示词页面添加
              </span>
            )}
          </div>
          {selectedPromptId && (
            <div className="flex items-center justify-between gap-3 pt-2">
              <span className="text-xs" style={{ color: 'var(--fg-tertiary)' }}>
                应用方式
              </span>
              <div
                className="inline-flex rounded-full p-0.5"
                style={{ background: 'var(--bg-button-tertiary-hover)' }}
              >
                {([
                  ['override', '替换 core'],
                  ['append', '追加 core'],
                ] as const).map(([mode, label]) => {
                  const active = selectedPromptMode === mode;
                  return (
                    <button
                      key={mode}
                      type="button"
                      className="rounded-full px-2.5 py-1 text-xs transition-colors"
                      style={{
                        background: active ? 'var(--accent-soft)' : 'transparent',
                        color: active ? 'var(--icon-accent)' : 'var(--fg-secondary)',
                      }}
                      onClick={() => setSelectedPromptMode(mode)}
                    >
                      {label}
                    </button>
                  );
                })}
              </div>
            </div>
          )}
          <DialogFooter>
            <Button variant="outline" onClick={clearSelectedPrompt}>
              清除选择
            </Button>
            <Button onClick={() => setPromptDialogOpen(false)}>
              确定
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </div>
  );
}
