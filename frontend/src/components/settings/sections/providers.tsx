import { useEffect, useState, useCallback, useRef } from 'react';
import { cn } from '@/lib/utils';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { Label } from '@/components/ui/label';
import { TextTooltip } from '@/components/ui/text-tooltip';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select';
import {
  Dialog,
  DialogContent,
  DialogHeader,
  DialogTitle,
  DialogFooter,
  DialogDescription,
} from '@/components/ui/dialog';
import { Switch } from '@/components/ui/switch';
import { Settings, Plus, Trash2, Eye, EyeOff, Loader2, ExternalLink, RefreshCw, CheckCircle2 } from 'lucide-react';
import { toast } from '@/utils/toast';
import { configApi, type SubscriptionLoginHandle } from '@/api/config';
import { getApiErrorMessage } from '@/api/errors';
import { useModelStore } from '@/store/modelStore';
import type {
  ConfigData,
  ContextWindowLimit,
  ConversationTitleModel,
  ModelProviderConfig,
} from '@/types/model';

const AUTH_OPTIONS: {
  value: 'api_key' | 'chatgpt' | 'copilot' | 'claude';
  label: string;
  description: string;
}[] = [
  { value: 'api_key', label: 'API Key', description: '使用 API Key 认证' },
  { value: 'chatgpt', label: 'ChatGPT Plus/Pro', description: '使用官方订阅授权' },
  { value: 'copilot', label: 'GitHub Copilot', description: 'OAuth 设备码登录' },
  { value: 'claude', label: 'Claude (Anthropic)', description: '从 Claude CLI 导入' },
];

const DEFAULT_SUBAGENT_CONCURRENCY_LIMIT = 4;

const DEFAULT_PROVIDER_CONFIG: ModelProviderConfig = {
  name: '',
  models: [],
  api_key: '',
  base_url: '',
  organization: '',
  project: '',
  hidden_models: [],
  enabled: false,
  max_concurrent_subagents: DEFAULT_SUBAGENT_CONCURRENCY_LIMIT,
};

function slugify(text: string): string {
  return text
    .toLowerCase()
    .replace(/[^a-z0-9一-鿿]+/g, '-')
    .replace(/^-+|-+$/g, '')
    .slice(0, 40);
}

export function ProvidersSection() {
  const [config, setConfig] = useState<ConfigData | null>(null);
  const [loading, setLoading] = useState(true);
  const [savingTitleModel, setSavingTitleModel] = useState(false);

  // 统一编辑/新增对话框
  const [editDialogOpen, setEditDialogOpen] = useState(false);
  const [editProviderId, setEditProviderId] = useState<string | null>(null);
  const [editForm, setEditForm] = useState<ModelProviderConfig>({ ...DEFAULT_PROVIDER_CONFIG });
  const [editNameInput, setEditNameInput] = useState('');
  const [editIdInput, setEditIdInput] = useState('');
  const [editNewModelInput, setEditNewModelInput] = useState('');
  const [editFetchingModels, setEditFetchingModels] = useState(false);
  const [editSaving, setEditSaving] = useState(false);

  // 删除后的撤销快照
  const [deletedProvider, setDeletedProvider] = useState<{
    id: string;
    config: ModelProviderConfig;
    settings: Partial<Pick<ConfigData, 'default_provider' | 'default_model' | 'conversation_title_model'>>;
  } | null>(null);

  // 订阅登录流程
  const [loginHandle, setLoginHandle] = useState<SubscriptionLoginHandle | null>(null);
  const [loginPolling, setLoginPolling] = useState(false);
  const [loginError, setLoginError] = useState<string | null>(null);
  const [enterpriseDomain, setEnterpriseDomain] = useState('');
  const pollTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const activeLoginRef = useRef<{ providerId: string; handle: SubscriptionLoginHandle } | null>(null);

  // 额度查询
  const [quotaInfo, setQuotaInfo] = useState<Record<string, unknown> | null>(null);
  const [quotaLoading, setQuotaLoading] = useState(false);

  // 默认模型的元数据（用于判断是否渲染思考/推理控件）
  const modelMetadata = useModelStore((s) => s.modelMetadata);

  const loadConfig = useCallback(async () => {
    try {
      setLoading(true);
      const data = await configApi.get();
      setConfig(data);
      // 同步刷新全局 modelStore，使聊天侧的模型选择器即时更新
      useModelStore.getState().loadConfig({ force: true });
    } catch {
      toast.error('加载配置失败');
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => { loadConfig(); }, [loadConfig]);

  // 默认提供商变更时加载其模型元数据
  useEffect(() => {
    const pid = config?.default_provider;
    if (pid) void useModelStore.getState().loadMetadata(pid);
  }, [config?.default_provider]);

  const getEnabledProviders = (): string[] => {
    if (!config) return [];
    return Object.keys(config.provider).filter(p => config.provider[p]?.enabled);
  };

  const getProviderDisplayName = (providerId: string): string => {
    return config?.provider?.[providerId]?.name || providerId;
  };

  const getVisibleProviderModels = (providerId: string): string[] => {
    const provider = config?.provider?.[providerId];
    if (!provider) return [];
    const hidden = new Set(provider.hidden_models || []);
    return (provider.models || []).filter((model) => !hidden.has(model));
  };

  const handleDefaultProviderChange = async (provider: string) => {
    if (!config) return;
    const prev = config.default_provider;
    const prevModel = config.default_model || '';
    const visibleModels = getVisibleProviderModels(provider);
    const nextModel = visibleModels.includes(prevModel) ? prevModel : (visibleModels[0] || '');
    setConfig({ ...config, default_provider: provider, default_model: nextModel });
    try {
      await configApi.update({ default_provider: provider, default_model: nextModel });
      await useModelStore.getState().loadConfig({ force: true });
      toast.success('默认提供商已更新');
    } catch {
      setConfig(c => c ? { ...c, default_provider: prev, default_model: prevModel } : c);
      toast.error('保存失败');
    }
  };

  const handleDefaultModelChange = async (model: string) => {
    if (!config) return;
    const prev = config.default_model || '';
    setConfig({ ...config, default_model: model });
    try {
      await configApi.update({ default_model: model });
      await useModelStore.getState().loadConfig({ force: true });
      toast.success('默认模型已更新');
    } catch {
      setConfig(c => c ? { ...c, default_model: prev } : c);
      toast.error('保存失败');
    }
  };

  const handleTitleModelChange = async (selection: ConversationTitleModel) => {
    setSavingTitleModel(true);
    try {
      await configApi.update({ conversation_title_model: selection });
      setConfig(current => current ? { ...current, conversation_title_model: selection } : current);
      await useModelStore.getState().loadConfig({ force: true });
    } catch (error) {
      toast.error(getApiErrorMessage(error, '标题设置保存失败'));
    } finally {
      setSavingTitleModel(false);
    }
  };

  const handleContextWindowChange = async (value: string) => {
    if (!config) return;
    const previous = config.context_window ?? null;
    const contextWindow = (value === 'max' ? null : Number(value)) as ContextWindowLimit;
    setConfig({ ...config, context_window: contextWindow });
    try {
      await configApi.update({ context_window: contextWindow });
      await useModelStore.getState().loadConfig({ force: true });
      toast.success('上下文窗口已更新');
    } catch {
      setConfig(current => current ? { ...current, context_window: previous } : current);
      toast.error('保存失败');
    }
  };

  // 默认模型的思考模式/推理强度：写入 config，供新对话继承
  const handleDefaultThinkingChange = async (enabled: boolean) => {
    if (!config) return;
    const prev = config.default_thinking_enabled ?? null;
    setConfig({ ...config, default_thinking_enabled: enabled });
    try {
      await configApi.update({ default_thinking_enabled: enabled });
      await useModelStore.getState().loadConfig({ force: true });
      toast.success('默认思考模式已更新');
    } catch {
      setConfig(c => c ? { ...c, default_thinking_enabled: prev } : c);
      toast.error('保存失败');
    }
  };

  const handleDefaultEffortChange = async (level: string) => {
    if (!config) return;
    const prev = config.default_reasoning_effort ?? null;
    const next = config.default_reasoning_effort === level ? null : level;
    setConfig({ ...config, default_reasoning_effort: next });
    try {
      await configApi.update({ default_reasoning_effort: next });
      await useModelStore.getState().loadConfig({ force: true });
      toast.success('默认推理强度已更新');
    } catch {
      setConfig(c => c ? { ...c, default_reasoning_effort: prev } : c);
      toast.error('保存失败');
    }
  };

  // ── 统一打开对话框：providerId 为 null 表示新建 ──
  const openEditDialog = (providerId: string | null) => {
    if (providerId) {
      const cfg = config?.provider?.[providerId] ?? { ...DEFAULT_PROVIDER_CONFIG, name: providerId };
      setEditProviderId(providerId);
      setEditForm({ ...DEFAULT_PROVIDER_CONFIG, ...cfg, hidden_models: [...(cfg.hidden_models || [])] });
      setEditNameInput(cfg.name || providerId);
      setEditIdInput(providerId);
    } else {
      setEditProviderId(null);
      setEditForm({ ...DEFAULT_PROVIDER_CONFIG });
      setEditNameInput('');
      setEditIdInput('');
    }
    setEditNewModelInput('');
    setQuotaInfo(null);
    setLoginError(null);
    setEnterpriseDomain('');
    setEditDialogOpen(true);
    // 打开编辑弹窗时，若该提供商配置了订阅则自动查询额度
    if (providerId) {
      const pc = config?.provider?.[providerId];
      if (pc?.auth?.subscription) {
        void handleFetchQuota(providerId);
      }
    }
  };

  const handleNameInputChange = (name: string) => {
    setEditNameInput(name);
    if (!editProviderId && (!editIdInput || editIdInput === slugify(editNameInput))) {
      setEditIdInput(slugify(name));
    }
  };

  const handleEditAddModel = () => {
    const name = editNewModelInput.trim();
    if (!name) return;
    if (!editForm.models.includes(name)) {
      setEditForm(f => ({ ...f, models: [...f.models, name] }));
    }
    setEditNewModelInput('');
  };

  const toggleModelHidden = (modelName: string) => {
    setEditForm(f => {
      const hidden = new Set(f.hidden_models || []);
      if (hidden.has(modelName)) hidden.delete(modelName);
      else hidden.add(modelName);
      return { ...f, hidden_models: [...hidden] };
    });
  };

  const handleSaveProvider = async () => {
    const name = editNameInput.trim();
    if (!name) { toast.error('请输入显示名称'); return; }
    const limit = editForm.max_concurrent_subagents ?? DEFAULT_SUBAGENT_CONCURRENCY_LIMIT;
    if (!Number.isInteger(limit) || limit < 1) {
      toast.error('子代理并发上限必须是大于 0 的整数');
      return;
    }
    const id = editIdInput.trim();
    if (!editProviderId && !id) { toast.error('请输入提供商 ID'); return; }
    if (!editProviderId && config?.provider?.[id]) { toast.error(`ID "${id}" 已存在`); return; }
    const providerConfig = { ...editForm, name, max_concurrent_subagents: limit };
    setEditSaving(true);
    try {
      if (editProviderId) {
        // 编辑现有
        const update = { provider_configs: { [editProviderId]: providerConfig } } as {
          provider_configs: Record<string, Partial<ModelProviderConfig>>;
          default_model?: string;
        };
        if (config?.default_provider === editProviderId) {
          const hidden = new Set(providerConfig.hidden_models || []);
          const visibleModels = (providerConfig.models || []).filter((model) => !hidden.has(model));
          if (!visibleModels.includes(config.default_model || '')) {
            update.default_model = visibleModels[0] || '';
          }
        }
        await configApi.update(update);
      } else {
        // 新建
        await configApi.addProvider({
          id,
          name,
          base_url: providerConfig.base_url,
          api_key: providerConfig.api_key,
          max_concurrent_subagents: limit,
          auth: providerConfig.auth,
          models: providerConfig.models,
          hidden_models: providerConfig.hidden_models,
          enabled: providerConfig.enabled,
          organization: providerConfig.organization,
          project: providerConfig.project,
          models_url_override: providerConfig.models_url_override,
          custom_user_agent: providerConfig.custom_user_agent,
        });
      }
      toast.success('已保存');
      setEditDialogOpen(false);
      await loadConfig();
    } catch {
      toast.error('保存失败');
    } finally {
      setEditSaving(false);
    }
  };

  const handleDeleteProvider = async (providerId: string) => {
    if (!config || editSaving) return;
    const provider = config.provider?.[providerId];
    if (!provider) return;
    const titleModel = config.conversation_title_model;
    const snapshot = {
      id: providerId,
      config: {
        ...provider,
        models: [...(provider.models || [])],
        hidden_models: [...(provider.hidden_models || [])],
      },
      settings: {
        ...(config.default_provider === providerId
          ? { default_provider: config.default_provider, default_model: config.default_model }
          : {}),
        ...(titleModel?.provider_id === providerId && provider.enabled
          && (!titleModel.model_id || provider.models?.includes(titleModel.model_id))
          ? { conversation_title_model: titleModel }
          : {}),
      },
    };
    setEditSaving(true);
    try {
      await configApi.deleteProvider(providerId);
      setDeletedProvider(snapshot);
      setEditDialogOpen(false);
      await loadConfig();
    } catch {
      toast.error('删除失败');
    } finally {
      setEditSaving(false);
    }
  };

  const handleUndoDeleteProvider = async () => {
    if (!deletedProvider || editSaving) return;
    setEditSaving(true);
    try {
      await configApi.update({
        provider_configs: { [deletedProvider.id]: deletedProvider.config },
        ...deletedProvider.settings,
      });
      setDeletedProvider(null);
      await loadConfig();
    } catch {
      toast.error('恢复失败');
    } finally {
      setEditSaving(false);
    }
  };

  // 新建模式下先保存 provider 到后端，返回 provider id
  const ensureProviderSaved = async (): Promise<string | null> => {
    if (editProviderId) return editProviderId;
    const id = editIdInput.trim();
    if (!id || !editNameInput.trim()) {
      toast.error('请先填写名称和 ID');
      return null;
    }
    if (config?.provider?.[id]) {
      toast.error(`ID "${id}" 已存在`);
      return null;
    }
    try {
      const providerConfig = { ...editForm, name: editNameInput.trim() };
      await configApi.addProvider({
        id,
        name: providerConfig.name,
        base_url: providerConfig.base_url,
        api_key: providerConfig.api_key,
        max_concurrent_subagents: providerConfig.max_concurrent_subagents,
        auth: providerConfig.auth,
        models: providerConfig.models,
        hidden_models: providerConfig.hidden_models,
        enabled: providerConfig.enabled,
        organization: providerConfig.organization,
        project: providerConfig.project,
        models_url_override: providerConfig.models_url_override,
        custom_user_agent: providerConfig.custom_user_agent,
      });
      setEditProviderId(id);
      await loadConfig();
      return id;
    } catch {
      toast.error('保存失败');
      return null;
    }
  };

  // ChatGPT 在浏览器授权后回调；Copilot 继续使用设备码。
  const handleStartSubscriptionLogin = async (subscription: 'chatgpt' | 'copilot') => {
    const pid = await ensureProviderSaved();
    if (!pid) return;
    setLoginError(null);
    try {
      const handle = await configApi.startSubscriptionLogin(pid, subscription, enterpriseDomain || undefined);
      activeLoginRef.current = { providerId: pid, handle };
      setLoginHandle(handle);
      setLoginPolling(true);
      window.open(handle.verification_uri, '_blank');
      pollLogin(pid, subscription, handle);
    } catch (e) {
      setLoginError(String(e) || '启动登录失败');
    }
  };

  const pollLogin = async (pid: string, subscription: string, handle: SubscriptionLoginHandle) => {
    try {
      const result = await configApi.pollSubscriptionLogin(pid, subscription, handle);
      if (activeLoginRef.current?.handle !== handle) return;
      if (result.status === 'ok') {
        activeLoginRef.current = null;
        setLoginPolling(false);
        setLoginHandle(null);
        toast.success('登录成功');
        await loadConfig();
        // 同步 editForm.auth（用 pid 直接查找，避免闭包中的 stale state）
        const updated = await configApi.get();
        const pc = updated.provider?.[pid];
        if (pc?.auth) {
          setEditForm(f => ({ ...f, auth: pc.auth }));
        }
        if (subscription === 'chatgpt' && !pc?.auth?.scopes?.includes('chatgpt.tokens.use.direct')) {
          toast.error('已登录，请继续授权订阅使用');
          return;
        }
        // 使用登录账号的授权拉取模型目录。
        try {
          const { models } = await configApi.refreshProviderModels(pid);
          setEditForm(f => ({ ...f, models }));
          if (models?.length) {
            toast.success(`获取到 ${models.length} 个模型`);
            await loadConfig();
          }
        } catch (error) {
          toast.error(getApiErrorMessage(error, '模型目录获取失败'));
        }
        handleFetchQuota(pid);
      } else {
        pollTimerRef.current = setTimeout(() => pollLogin(pid, subscription, handle), (handle.interval || 5) * 1000);
      }
    } catch (e) {
      if (activeLoginRef.current?.handle !== handle) return;
      activeLoginRef.current = null;
      setLoginPolling(false);
      setLoginError(getApiErrorMessage(e, '授权失败'));
    }
  };

  const handleCancelLogin = () => {
    const active = activeLoginRef.current;
    activeLoginRef.current = null;
    if (active) void configApi.cancelSubscriptionLogin(active.providerId, active.handle).catch((error) => {
      toast.error(getApiErrorMessage(error, '取消授权失败'));
    });
    if (pollTimerRef.current) {
      clearTimeout(pollTimerRef.current);
      pollTimerRef.current = null;
    }
    setLoginPolling(false);
    setLoginHandle(null);
    setLoginError(null);
  };

  // Claude 保留现有的本地命令行凭据导入。
  const handleImportCliCredentials = async (subscription: 'claude') => {
    const pid = await ensureProviderSaved();
    if (!pid) return;
    try {
      await configApi.importCliCredentials(pid, subscription);
      toast.success('凭据导入成功');
      await loadConfig();
      // 同步 editForm.auth（用 pid 直接查找，避免闭包中的 stale state）
      const updated = await configApi.get();
      const pc = updated.provider?.[pid];
      if (pc?.auth) {
        setEditForm(f => ({ ...f, auth: pc.auth }));
      }
      handleFetchQuota(pid);
    } catch (error) {
      toast.error(getApiErrorMessage(error, '导入失败'));
    }
  };

  // ── 额度查询 ──
  const handleFetchQuota = async (pid?: string) => {
    const providerId = pid || editProviderId || editIdInput.trim();
    if (!providerId) return;
    try {
      setQuotaLoading(true);
      const quota = await configApi.getProviderQuota(providerId);
      setQuotaInfo(quota);
    } catch {
      toast.error('额度查询失败');
    } finally {
      setQuotaLoading(false);
    }
  };

  // ── 强制刷新模型列表 ──
  const handleRefreshModels = async () => {
    const pid = editProviderId || editIdInput.trim();
    if (!pid) return;
    try {
      setEditFetchingModels(true);
      const { models } = await configApi.refreshProviderModels(pid);
      setEditForm(f => ({ ...f, models }));
      if (models?.length) {
        toast.success(`获取到 ${models.length} 个模型`);
      } else {
        toast.error('未获取到模型');
      }
      await loadConfig();
    } catch {
      toast.error('获取失败');
    } finally {
      setEditFetchingModels(false);
    }
  };

  // 组件卸载时清理轮询定时器
  useEffect(() => {
    return () => {
      if (pollTimerRef.current) {
        clearTimeout(pollTimerRef.current);
      }
      const active = activeLoginRef.current;
      activeLoginRef.current = null;
      if (active) void configApi.cancelSubscriptionLogin(active.providerId, active.handle);
    };
  }, []);

  if (loading) {
    return (
      <div className="flex items-center justify-center h-full">
        <Loader2 className="h-5 w-5 animate-spin mr-2" style={{ color: 'var(--icon-accent)' }} />
        <span style={{ color: 'var(--fg-tertiary)' }}>加载中...</span>
      </div>
    );
  }

  const enabledProviders = getEnabledProviders();
  const titleProviders = enabledProviders.filter((id) => config?.provider[id]?.models?.length);
  const titleSettings = config?.conversation_title_model ?? { enabled: false, provider_id: null, model_id: null };
  const titleProviderId = titleSettings.provider_id && titleProviders.includes(titleSettings.provider_id)
    ? titleSettings.provider_id : '';
  const titleModels = titleProviderId ? config?.provider[titleProviderId].models ?? [] : [];
  const titleModelId = titleSettings.model_id && titleModels.includes(titleSettings.model_id) ? titleSettings.model_id : '';
  const providerIds = config ? Object.keys(config.provider) : [];
  const defaultProviderModels = config?.default_provider ? getVisibleProviderModels(config.default_provider) : [];
  const defaultMeta = config?.default_provider
    ? modelMetadata[config.default_provider]?.[config.default_model || '']
    : undefined;
  const defaultEffortSpec = defaultMeta?.reasoning_effort;
  const defaultThinkingSpec = defaultMeta?.thinking;
  const effectiveDefaultThinking = config?.default_thinking_enabled ?? defaultThinkingSpec?.default_enabled ?? false;
  const isEditMode = !!editProviderId;
  const currentSubscription = editForm.auth?.subscription;
  const isSubscribed = !!currentSubscription;
  const isLoggedIn = !!editForm.auth?.access;
  const hasPlanPermission = currentSubscription !== 'chatgpt' || !!editForm.auth?.scopes?.includes('chatgpt.tokens.use.direct');
  const loginUserCode = loginHandle?.user_code;
  const isReverseProxy = editProviderId ? config?.provider?.[editProviderId]?.source === 'reverse_proxy' : false;

  return (
    <div className="flex flex-col h-full" style={{ fontFamily: 'var(--font-sans)' }}>
      {/* Fixed header */}
      <div className="flex-shrink-0 px-6 pt-6 pb-4">
        <h1 className="text-2xl font-semibold mb-1" style={{ color: 'var(--fg-85)' }}>供应商</h1>
        <p className="text-sm" style={{ color: 'var(--fg-secondary)' }}>配置 API 端点与模型</p>
      </div>

      {/* Scrollable content */}
      <div className="flex-1 overflow-y-auto custom-scrollbar min-h-0 px-6 pb-6 space-y-6">

      {/* Default provider */}
      <div
        className="rounded-xl overflow-hidden"
        style={{ border: '0.5px solid var(--border)' }}
      >
        <div
          className="px-4 py-2.5 text-sm font-medium"
          style={{ background: 'var(--bg-button-secondary)', borderBottom: '0.5px solid var(--border)' }}
        >
          全局设置
        </div>
        <div className="px-4 py-3 space-y-4">
          <div className="grid gap-4 md:grid-cols-3">
          <div className="space-y-2">
            <Label className="text-sm" style={{ color: 'var(--fg-85)' }}>默认提供商</Label>
            {enabledProviders.length > 0 ? (
              <Select value={config?.default_provider || ''} onValueChange={handleDefaultProviderChange}>
                <SelectTrigger>
                  <SelectValue placeholder="选择默认提供商" />
                </SelectTrigger>
                <SelectContent>
                  {enabledProviders.map((p) => (
                    <SelectItem key={p} value={p}>{getProviderDisplayName(p)}</SelectItem>
                  ))}
                </SelectContent>
              </Select>
            ) : (
              <p className="text-xs" style={{ color: 'var(--fg-tertiary)' }}>请先启用至少一个提供商</p>
            )}
          </div>
          <div className="space-y-2">
            <Label className="text-sm" style={{ color: 'var(--fg-85)' }}>默认模型</Label>
            {config?.default_provider && defaultProviderModels.length > 0 ? (
              <Select value={config.default_model || ''} onValueChange={handleDefaultModelChange}>
                <SelectTrigger>
                  <SelectValue placeholder="选择默认模型" />
                </SelectTrigger>
                <SelectContent>
                  {defaultProviderModels.map((model) => (
                    <SelectItem key={model} value={model}>{model}</SelectItem>
                  ))}
                </SelectContent>
              </Select>
            ) : (
              <p className="text-xs" style={{ color: 'var(--fg-tertiary)' }}>默认提供商暂无可见模型</p>
            )}
          </div>
          <div className="space-y-2">
            <Label className="text-sm" style={{ color: 'var(--fg-85)' }}>上下文窗口</Label>
            <Select
              value={config?.context_window ? String(config.context_window) : 'max'}
              onValueChange={handleContextWindowChange}
            >
              <SelectTrigger>
                <SelectValue />
              </SelectTrigger>
              <SelectContent>
                <SelectItem value="200000">200K</SelectItem>
                <SelectItem value="400000">400K</SelectItem>
                <SelectItem value="600000">600K</SelectItem>
                <SelectItem value="max">模型最大值</SelectItem>
              </SelectContent>
            </Select>
          </div>
          </div>

          {/* 默认模型的思考模式与推理强度 */}
          {(defaultThinkingSpec?.toggleable || (defaultEffortSpec && defaultEffortSpec.levels?.length > 0)) && (
            <div className="flex flex-wrap items-center gap-x-8 gap-y-4 pt-1">
              {defaultThinkingSpec?.toggleable && (
                <div className="flex items-center gap-3">
                  <Label className="text-sm" style={{ color: 'var(--fg-85)' }}>默认思考模式</Label>
                  <Switch
                    checked={effectiveDefaultThinking}
                    onCheckedChange={handleDefaultThinkingChange}
                  />
                </div>
              )}
              {defaultEffortSpec && defaultEffortSpec.levels?.length > 0 && (
                <div className="flex items-center gap-2 flex-wrap">
                  <span className="text-sm" style={{ color: 'var(--fg-85)' }}>默认推理强度</span>
                  <div className="flex flex-wrap gap-1.5">
                    {defaultEffortSpec.levels.map((level) => {
                      const active = (config?.default_reasoning_effort ?? null) === level;
                      return (
                        <button
                          key={level}
                          className="px-2.5 py-1 rounded-full text-xs cursor-pointer transition-colors"
                          style={{
                            background: active ? 'var(--accent-soft)' : 'transparent',
                            color: active ? 'var(--icon-accent)' : 'var(--fg-tertiary)',
                            border: `0.5px solid ${active ? 'var(--icon-accent)' : 'var(--border)'}`,
                          }}
                          onClick={() => handleDefaultEffortChange(level)}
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
          <div className="grid gap-3 border-t border-[var(--border)] pt-3 md:grid-cols-3">
            <div className="min-w-0 space-y-2">
              <Label htmlFor="conversation-title-enabled" className="text-sm">自动生成对话标题</Label>
              <Select
                value={titleSettings.enabled ? 'on' : 'off'}
                disabled={savingTitleModel || !config}
                onValueChange={value => handleTitleModelChange({ ...titleSettings, enabled: value === 'on' })}
              >
                <SelectTrigger id="conversation-title-enabled" className="w-full">
                  <SelectValue />
                </SelectTrigger>
                <SelectContent position="popper" align="start">
                  <SelectItem value="on">开启</SelectItem>
                  <SelectItem value="off">关闭</SelectItem>
                </SelectContent>
              </Select>
            </div>
            <div className="min-w-0 space-y-2">
              <Label htmlFor="conversation-title-provider" className="text-sm">标题供应商</Label>
              <Select
                value={titleProviderId}
                disabled={savingTitleModel || titleProviders.length === 0}
                onValueChange={provider_id => handleTitleModelChange({ ...titleSettings, provider_id, model_id: null })}
              >
                <SelectTrigger id="conversation-title-provider" className="w-full">
                  <SelectValue placeholder={titleSettings.provider_id ? '原供应商不可用' : '选择供应商'} />
                </SelectTrigger>
                <SelectContent position="popper" align="start">
                  {titleProviders.map((id) => (
                    <SelectItem key={id} value={id}>{getProviderDisplayName(id)}</SelectItem>
                  ))}
                </SelectContent>
              </Select>
            </div>
            <div className="min-w-0 space-y-2">
              <Label htmlFor="conversation-title-model" className="text-sm">标题模型</Label>
              <Select
                value={titleModelId}
                disabled={savingTitleModel || titleModels.length === 0}
                onValueChange={model_id => handleTitleModelChange({ ...titleSettings, model_id })}
              >
                <SelectTrigger id="conversation-title-model" className="w-full">
                  <SelectValue placeholder={!titleProviderId ? '先选择供应商' : titleSettings.model_id ? '原模型不可用' : '选择模型'} />
                </SelectTrigger>
                <SelectContent position="popper" align="start">
                  {titleModels.map((model) => (
                    <SelectItem key={model} value={model}>{model}</SelectItem>
                  ))}
                </SelectContent>
              </Select>
            </div>
            <p className="text-xs leading-relaxed md:col-span-3" style={{ color: 'var(--fg-tertiary)' }}>
              {titleProviders.length === 0 ? '请先启用一个已配置模型的供应商。'
                : !titleSettings.enabled ? '关闭时使用输入开头，保留已选供应商和模型。'
                : !titleModelId ? '选定供应商和模型后生效；选好前使用输入开头。'
                : '只发送首条任务文本。优先关闭思考，不支持关闭时使用最低可用强度。'}
            </p>
          </div>
        </div>
      </div>

      {/* Provider list */}
      <div
        className="rounded-xl overflow-hidden"
        style={{ border: '0.5px solid var(--border)' }}
      >
        <div
          className="px-4 py-2.5 flex items-center justify-between"
          style={{ background: 'var(--bg-button-secondary)', borderBottom: '0.5px solid var(--border)' }}
        >
          <div className="flex items-center gap-2">
            <span className="text-sm font-medium" style={{ color: 'var(--fg-85)' }}>提供商</span>
            <span className="text-xs px-1.5 py-0.5 rounded-full" style={{ background: 'var(--accent-soft)', color: 'var(--icon-accent)' }}>
              {enabledProviders.length}/{providerIds.length}
            </span>
          </div>
          <button
            className="btn-secondary flex items-center gap-1 text-xs px-2.5 py-1 rounded-lg cursor-pointer"
            onClick={() => openEditDialog(null)}
          >
            <Plus className="h-3.5 w-3.5" />
            添加
          </button>
        </div>
        <div className="divide-y" style={{ '--tw-divide-opacity': 1, '--tw-divide-color': 'var(--border-light, rgba(255,247,240,0.05))' } as React.CSSProperties}>
          {providerIds.length > 0 ? (() => {
            if (!config) return null;
            const reverseProxyIds = providerIds.filter((pid) => config.provider[pid]?.source === 'reverse_proxy');
            const remoteIds = providerIds.filter((pid) => config.provider[pid]?.source !== 'reverse_proxy');
            const renderRow = (pid: string) => {
              const pc = config.provider[pid];
              const isReverseProxy = pc.source === 'reverse_proxy';
              return (
                <div
                  key={pid}
                  className="hover-row flex items-center justify-between px-4 py-2.5 cursor-pointer"
                  onClick={() => openEditDialog(pid)}
                >
                  <div className="flex items-center gap-3">
                    <Settings className="h-4 w-4" style={{ color: 'var(--icon-tertiary)' }} />
                    <span className="text-sm font-medium" style={{ color: 'var(--fg-85)' }}>{pc.name || pid}</span>
                    {isReverseProxy ? (
                      <span className="text-xs px-1.5 py-0.5 rounded-full" style={{ background: 'color-mix(in srgb, var(--icon-accent) 15%, transparent)', color: 'var(--icon-accent)' }}>
                        本地代理
                      </span>
                    ) : null}
                    {pc.enabled && (
                      <span className="text-xs px-1.5 py-0.5 rounded-full" style={{ background: 'color-mix(in srgb, var(--accent-green) 15%, transparent)', color: 'var(--accent-green)' }}>
                        已启用
                      </span>
                    )}
                  </div>
                  <span className="text-xs" style={{ color: 'var(--fg-tertiary)' }}>
                    {pc.models?.length || 0} 个模型
                  </span>
                </div>
              );
            };
            const renderGroup = (label: string, ids: string[]) => {
              if (ids.length === 0) return null;
              return (
                <>
                  <div
                    className="px-4 py-1.5 text-xs font-medium"
                    style={{ background: 'var(--bg-button-secondary)', color: 'var(--fg-tertiary)' }}
                  >
                    {label} ({ids.length})
                  </div>
                  {ids.map(renderRow)}
                </>
              );
            };
            return (
              <>
                {renderGroup('本地代理', reverseProxyIds)}
                {renderGroup('远程配置', remoteIds)}
              </>
            );
          })() : (
            <div className="px-4 py-8 text-center" style={{ color: 'var(--fg-tertiary)' }}>
              <p className="text-sm">暂无已配置的提供商</p>
            </div>
          )}
        </div>
      </div>

      {deletedProvider && (
        <div
          className="flex items-center justify-between gap-3 rounded-xl px-4 py-2.5 text-sm"
          style={{ background: 'var(--accent-soft)', border: '0.5px solid var(--border)' }}
          role="status"
        >
          <span className="min-w-0 truncate" style={{ color: 'var(--fg-85)' }}>
            已删除「{deletedProvider.config.name || deletedProvider.id}」
          </span>
          <button
            className="hover-row flex-shrink-0 rounded-md px-2 py-1 text-xs font-medium cursor-pointer bg-transparent border-none disabled:cursor-not-allowed disabled:opacity-50"
            style={{ color: 'var(--icon-accent)' }}
            onClick={() => void handleUndoDeleteProvider()}
            disabled={editSaving}
          >
            撤销
          </button>
        </div>
      )}
      </div>

      {/* Footer spacer */}
      <div className="flex-shrink-0 h-2" />

      {/* ── 统一编辑/新增对话框 ── */}
      <Dialog open={editDialogOpen} onOpenChange={(open) => { if (!open && !editSaving) setEditDialogOpen(false); }}>
        <DialogContent
          className="flex flex-col gap-0 overflow-hidden p-0 sm:max-w-[980px]"
          style={{ width: 'min(980px, calc(100vw - 32px))', height: 'min(560px, calc(100vh - 24px))', borderRadius: 'var(--radius-2xl)' }}
          showCloseButton={false}
        >
          <DialogHeader className="flex-shrink-0 border-b px-6 py-2.5" style={{ borderColor: 'var(--border)' }}>
            <DialogTitle className="text-base">{isEditMode ? (editForm.name || editProviderId) : '添加提供商'}</DialogTitle>
            <DialogDescription className="text-xs">
              {isReverseProxy
                ? '本地代理提供商：由 launcher 通过 SSH 反向隧道注入，模型来自本地 server'
                : isEditMode ? '修改后点击保存生效' : '配置一个新的 AI 模型提供商'}
            </DialogDescription>
          </DialogHeader>

          <div className="min-h-0 flex-1 px-6 py-2.5">
            <div className="grid h-full grid-cols-2 gap-6">
              {/* ── 左列：基本配置 ── */}
              <div className="flex min-h-0 flex-col gap-2">
                <div className="grid grid-cols-2 gap-3">
                  <div className="flex items-center gap-2">
                    <Switch
                      checked={editForm.enabled}
                      onCheckedChange={(checked) => setEditForm(f => ({ ...f, enabled: checked }))}
                      disabled={editSaving}
                    />
                    <Label>启用此提供商</Label>
                  </div>
                  <div className="space-y-1">
                    <Label className="text-xs">子代理并发上限</Label>
                    <Input
                      type="number"
                      min={1}
                      step={1}
                      value={editForm.max_concurrent_subagents ?? DEFAULT_SUBAGENT_CONCURRENCY_LIMIT}
                      onChange={(e) => setEditForm(f => ({ ...f, max_concurrent_subagents: Number(e.target.value) }))}
                      disabled={editSaving}
                    />
                  </div>
                </div>

                {isReverseProxy ? (
                  <div className="space-y-2 rounded-lg p-3 text-xs" style={{ background: 'var(--bg-button-secondary)', border: '0.5px solid var(--border)' }}>
                    <div className="flex items-center gap-1.5" style={{ color: 'var(--icon-accent)' }}>
                      <span className="font-medium">反向代理</span>
                    </div>
                    <p style={{ color: 'var(--fg-secondary)' }}>
                      此提供商通过 SSH 反向隧道桥接本地 server 的 provider。模型列表由本地配置决定，断开 SSH 连接时自动清理。
                    </p>
                    <div className="space-y-1 pt-1" style={{ color: 'var(--fg-tertiary)' }}>
                      <div>Base URL: <span className="font-mono">{editForm.base_url || '—'}</span></div>
                      <div>模型数量: {editForm.models.length}</div>
                    </div>
                  </div>
                ) : (
                  <>
                    <div className={isEditMode ? 'space-y-1' : 'grid grid-cols-2 gap-3'}>
                      <div className="space-y-1">
                        <Label className="text-xs">显示名称</Label>
                        <Input
                          value={editNameInput}
                          onChange={(e) => handleNameInputChange(e.target.value)}
                          placeholder="例如：My OpenAI"
                          disabled={editSaving}
                        />
                      </div>
                      {!isEditMode && (
                        <div className="space-y-1">
                          <Label className="text-xs">提供商 ID</Label>
                          <Input
                            value={editIdInput}
                            onChange={(e) => setEditIdInput(e.target.value)}
                            placeholder="自动生成"
                            disabled={editSaving}
                          />
                        </div>
                      )}
                    </div>

                    <div className="space-y-1">
                      <Label className="text-xs">认证方式</Label>
                      <Select
                        value={currentSubscription || 'api_key'}
                        onValueChange={(v) => {
                          const sub = v === 'api_key' ? undefined : v as 'chatgpt' | 'copilot' | 'claude';
                          setEditForm(f => ({
                            ...f,
                            auth: sub ? { type: 'oauth', subscription: sub } : undefined,
                          }));
                          setQuotaInfo(null);
                        }}
                        disabled={editSaving}
                      >
                        <SelectTrigger className="w-full"><SelectValue /></SelectTrigger>
                        <SelectContent>
                          {AUTH_OPTIONS.map(opt => (
                            <SelectItem key={opt.value} value={opt.value} textValue={opt.label}>
                              <div className="flex flex-col">
                                <span>{opt.label}</span>
                                <span className="text-xs" style={{ color: 'var(--fg-tertiary)' }}>{opt.description}</span>
                              </div>
                            </SelectItem>
                          ))}
                        </SelectContent>
                      </Select>
                    </div>

                    {isSubscribed && (
                      <div className="space-y-2 rounded-lg p-2.5" style={{ background: 'var(--bg-button-secondary)', border: '0.5px solid var(--border)' }}>
                        {currentSubscription === 'copilot' && !isLoggedIn && (
                          <Input
                            value={enterpriseDomain}
                            onChange={(e) => setEnterpriseDomain(e.target.value)}
                            placeholder="企业版域名（可选，如 github.example.com）"
                            disabled={editSaving}
                          />
                        )}
                        {(!isLoggedIn || !hasPlanPermission) && (currentSubscription === 'chatgpt' || currentSubscription === 'copilot') && (
                          <Button
                            variant="outline"
                            size="sm"
                            className="w-full"
                            onClick={() => handleStartSubscriptionLogin(currentSubscription as 'chatgpt' | 'copilot')}
                            disabled={loginPolling || editSaving}
                          >
                            {loginPolling ? <Loader2 className="h-4 w-4 mr-1 animate-spin" /> : null}
                            {loginPolling ? '等待授权...' : currentSubscription === 'chatgpt' ? (isLoggedIn ? '授权订阅使用' : '使用 ChatGPT 继续') : '登录'}
                          </Button>
                        )}
                        {!isLoggedIn && currentSubscription === 'claude' && (
                          <Button
                            variant="outline"
                            size="sm"
                            className="w-full"
                            onClick={() => handleImportCliCredentials('claude')}
                            disabled={editSaving}
                          >
                            从 CLI 导入凭据
                          </Button>
                        )}
                        {isLoggedIn && (
                          <div className="space-y-1 text-xs" style={{ color: 'var(--accent-green)' }}>
                            <div className="flex items-center gap-1.5">
                              <CheckCircle2 className="h-3.5 w-3.5" />
                              <span>{editForm.auth?.account_name || '已登录'}</span>
                            </div>
                            {editForm.auth?.account_email && (
                              <p className="ml-5" style={{ color: 'var(--fg-tertiary)' }}>{editForm.auth.account_email}</p>
                            )}
                            {!hasPlanPermission && <p className="ml-5" style={{ color: 'var(--fg-secondary)' }}>尚未授权订阅使用</p>}
                          </div>
                        )}
                        {loginError && (
                          <p className="text-xs" style={{ color: 'var(--accent-red)' }}>{loginError}</p>
                        )}
                      </div>
                    )}

                    {!isSubscribed && (
                      <>
                        <div className="grid grid-cols-2 gap-3">
                          <div className="space-y-1">
                            <Label className="text-xs">API Key</Label>
                            <Input
                              type="password"
                              value={editForm.api_key || ''}
                              onChange={(e) => setEditForm(f => ({ ...f, api_key: e.target.value }))}
                              placeholder="输入 API Key"
                              disabled={editSaving}
                            />
                          </div>
                          <div className="space-y-1">
                            <Label className="text-xs">Base URL</Label>
                            <Input
                              value={editForm.base_url || ''}
                              onChange={(e) => setEditForm(f => ({ ...f, base_url: e.target.value }))}
                              placeholder="https://api.example.com/v1"
                              disabled={editSaving}
                            />
                          </div>
                        </div>

                        <div className="grid grid-cols-2 gap-3">
                          <div className="space-y-1">
                            <Label className="text-xs">Organization</Label>
                            <Input
                              value={editForm.organization || ''}
                              onChange={(e) => setEditForm(f => ({ ...f, organization: e.target.value }))}
                              placeholder="可选"
                              disabled={editSaving}
                            />
                          </div>
                          <div className="space-y-1">
                            <Label className="text-xs">Project</Label>
                            <Input
                              value={editForm.project || ''}
                              onChange={(e) => setEditForm(f => ({ ...f, project: e.target.value }))}
                              placeholder="可选"
                              disabled={editSaving}
                            />
                          </div>
                        </div>

                        <div className="grid grid-cols-2 gap-3">
                          <div className="space-y-1">
                            <Label className="text-xs">模型列表 URL</Label>
                            <Input
                              value={editForm.models_url_override || ''}
                              onChange={(e) => setEditForm(f => ({ ...f, models_url_override: e.target.value }))}
                              placeholder="留空则自动构造"
                              disabled={editSaving}
                            />
                          </div>
                          <div className="space-y-1">
                            <Label className="text-xs">User-Agent</Label>
                            <Input
                              value={editForm.custom_user_agent || ''}
                              onChange={(e) => setEditForm(f => ({ ...f, custom_user_agent: e.target.value }))}
                              placeholder="部分端点需要白名单 UA"
                              disabled={editSaving}
                            />
                          </div>
                        </div>
                      </>
                    )}
                  </>
                )}
              </div>

              {/* ── 右列：模型管理 + 额度 ── */}
              <div className="flex min-h-0 flex-col gap-2">
                <div className="flex min-h-0 flex-1 flex-col gap-2">
                  <Label className="text-xs">模型列表</Label>
                  {isReverseProxy ? (
                    <Button variant="outline" size="sm" onClick={handleRefreshModels} disabled={editFetchingModels || editSaving} className="w-full">
                      {editFetchingModels ? <Loader2 className="h-4 w-4 mr-1 animate-spin" /> : <RefreshCw className="h-4 w-4 mr-1" />}
                      {editFetchingModels ? '同步中...' : '同步本地模型'}
                    </Button>
                  ) : (
                    <>
                      <div className="flex gap-2">
                        <Input
                          value={editNewModelInput}
                          onChange={(e) => setEditNewModelInput(e.target.value)}
                          placeholder="输入模型名称"
                          onKeyDown={(e) => { if (e.key === 'Enter') { e.preventDefault(); handleEditAddModel(); } }}
                          className="flex-1"
                          disabled={editSaving}
                        />
                        <Button variant="outline" onClick={handleEditAddModel} disabled={editSaving || !editNewModelInput.trim()}>添加</Button>
                      </div>
                      <Button variant="outline" size="sm" onClick={handleRefreshModels} disabled={editFetchingModels || editSaving} className="w-full">
                        {editFetchingModels ? <Loader2 className="h-4 w-4 mr-1 animate-spin" /> : <RefreshCw className="h-4 w-4 mr-1" />}
                        {editFetchingModels ? '获取中...' : '从 API 获取模型列表'}
                      </Button>
                    </>
                  )}
                  {editForm.models.length > 0 ? (
                    <div className="min-h-0 flex-1 overflow-y-auto rounded-lg p-2 [scrollbar-width:none] [&::-webkit-scrollbar]:hidden" style={{ border: '0.5px solid var(--border)' }}>
                      <div className="grid grid-cols-2 gap-1">
                        {editForm.models.map((model) => {
                          const hidden = editForm.hidden_models?.includes(model);
                          return (
                            <div
                              key={model}
                              className={cn('hover-row flex items-center justify-between gap-1 rounded px-2 py-1 text-[13px]', hidden && 'is-muted')}
                            >
                              <span className="truncate" style={hidden ? { textDecoration: 'line-through', color: 'var(--fg-tertiary)' } : { color: 'var(--fg-85)' }}>{model}</span>
                              <TextTooltip content={hidden ? '显示此模型' : '隐藏此模型'}>
                                <button
                                  className="hover-row flex h-6 w-6 flex-shrink-0 items-center justify-center rounded border-none bg-transparent cursor-pointer disabled:cursor-not-allowed disabled:opacity-50"
                                  onClick={() => toggleModelHidden(model)}
                                  disabled={editSaving}
                                  style={{ color: 'var(--icon-tertiary)' }}
                                  aria-label={hidden ? '显示此模型' : '隐藏此模型'}
                                >
                                  {hidden ? <EyeOff className="h-3 w-3" /> : <Eye className="h-3 w-3" />}
                                </button>
                              </TextTooltip>
                            </div>
                          );
                        })}
                      </div>
                    </div>
                  ) : (
                    <p className="text-xs" style={{ color: 'var(--fg-tertiary)' }}>
                      {isReverseProxy ? '暂无模型，点击"同步本地模型"从本地 server 拉取' : '暂无模型，请添加或点击"获取列表"'}
                    </p>
                  )}
                </div>

                {isSubscribed && (
                  <div className="rounded-lg p-2.5 text-xs space-y-2" style={{ background: 'var(--bg-button-secondary)', border: '0.5px solid var(--border)' }}>
                    <div className="flex items-center justify-between">
                      <span className="font-medium" style={{ color: 'var(--fg-85)' }}>订阅额度</span>
                      {currentSubscription !== 'chatgpt' && <TextTooltip content="刷新额度">
                        <button
                          className="hover-row rounded p-1 cursor-pointer disabled:opacity-50"
                          style={{ color: 'var(--icon-accent)', border: 'none' }}
                          onClick={() => handleFetchQuota()}
                          disabled={quotaLoading}
                          aria-label="刷新额度"
                        >
                          {quotaLoading ? <Loader2 className="h-3 w-3 animate-spin" /> : <RefreshCw className="h-3 w-3" />}
                        </button>
                      </TextTooltip>}
                    </div>
                    {currentSubscription === 'chatgpt' ? (
                      <QuotaDisplay quota={{ subscription: 'chatgpt' }} />
                    ) : quotaInfo ? (
                      <QuotaDisplay quota={quotaInfo} />
                    ) : (
                      <p style={{ color: 'var(--fg-tertiary)' }}>{quotaLoading ? '查询中...' : '未查询'}</p>
                    )}
                  </div>
                )}
              </div>
            </div>
          </div>

          <DialogFooter className="flex-shrink-0 items-center justify-between border-t px-6 py-2.5 sm:justify-between" style={{ borderColor: 'var(--border)' }}>
            {isEditMode && !isReverseProxy ? (
              <Button
                variant="ghost"
                size="sm"
                className="text-destructive hover:text-destructive"
                style={{ color: 'var(--accent-red)' }}
                onClick={() => { if (editProviderId) void handleDeleteProvider(editProviderId); }}
                disabled={editSaving}
              >
                <Trash2 className="h-4 w-4 mr-1" />
                删除
              </Button>
            ) : <div />}
            <div className="flex gap-2">
              <Button variant="outline" onClick={() => setEditDialogOpen(false)} disabled={editSaving}>取消</Button>
              <Button onClick={handleSaveProvider} disabled={editSaving || !editNameInput.trim() || (!isEditMode && !editIdInput.trim())}>
                {editSaving && <Loader2 className="h-4 w-4 mr-1 animate-spin" />}
                保存
              </Button>
            </div>
          </DialogFooter>
        </DialogContent>
      </Dialog>
      {/* ── OAuth 登录中弹窗 ── */}
      <Dialog open={!!loginHandle} onOpenChange={(open) => { if (!open) handleCancelLogin(); }}>
        <DialogContent className="max-w-[440px]">
          <DialogHeader>
            <DialogTitle>订阅登录</DialogTitle>
            <DialogDescription>请在浏览器中完成授权</DialogDescription>
          </DialogHeader>
          {loginHandle && (
            <div className="space-y-4 py-2">
              {loginHandle.subscription === 'chatgpt' ? (
                <div className="space-y-3 text-sm">
                  <p>请在浏览器中登录，并允许 ChatTree 使用你的 ChatGPT 订阅额度。</p>
                  <Button variant="outline" onClick={() => window.open(loginHandle.verification_uri, '_blank')}>
                    <ExternalLink className="h-4 w-4 mr-2" />重新打开授权页面
                  </Button>
                </div>
              ) : <div className="space-y-2">
                <Label>授权链接</Label>
                <div className="flex items-center gap-2">
                  <Input readOnly value={loginHandle.verification_uri} className="flex-1 text-xs" />
                  <Button
                    variant="outline"
                    size="sm"
                    onClick={() => window.open(loginHandle.verification_uri, '_blank')}
                  >
                    <ExternalLink className="h-3.5 w-3.5" />
                  </Button>
                </div>
              </div>}
              {loginUserCode && <div className="space-y-2">
                <Label>用户代码</Label>
                <div
                  className="text-2xl font-mono font-bold text-center py-4 rounded-lg tracking-[0.3em]"
                  style={{ background: 'var(--bg-button-secondary)', border: '0.5px solid var(--border)', color: 'var(--fg-85)' }}
                >
                  {loginUserCode}
                </div>
                <button
                  className="w-full text-xs text-center cursor-pointer"
                  style={{ color: 'var(--icon-accent)', background: 'none', border: 'none' }}
                  onClick={() => { navigator.clipboard.writeText(loginUserCode); toast.success('已复制'); }}
                >
                  点击复制
                </button>
              </div>}
              {loginPolling && (
                <div className="flex items-center justify-center gap-2 text-sm" style={{ color: 'var(--fg-secondary)' }}>
                  <Loader2 className="h-4 w-4 animate-spin" />
                  等待授权完成...
                </div>
              )}
              {loginError && (
                <p className="text-sm text-center" style={{ color: 'var(--accent-red)' }}>{loginError}</p>
              )}
            </div>
          )}
          <DialogFooter>
            <Button variant="outline" onClick={handleCancelLogin}>取消</Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </div>
  );
}

// ── 额度格式化显示 ──
function QuotaDisplay({ quota }: { quota: Record<string, unknown> }) {
  const sub = typeof quota.subscription === 'string' ? quota.subscription : '';
  if (sub === 'chatgpt') {
    return (
      <Button variant="outline" size="sm" onClick={() => window.open('https://chatgpt.com/settings/usage', '_blank')}>
        <ExternalLink className="h-3.5 w-3.5 mr-1" />
        查看 ChatGPT 用量与应用限额
      </Button>
    );
  }
  if (sub === 'copilot') {
    const plan = typeof quota.plan === 'string' ? quota.plan : '';
    const snapshots = typeof quota.quota_snapshots === 'object' && quota.quota_snapshots !== null
      ? quota.quota_snapshots as Record<string, unknown>
      : null;
    return (
      <div className="space-y-1">
        {plan && (
          <div className="flex items-center justify-between">
            <span style={{ color: 'var(--fg-secondary)' }}>套餐</span>
            <span style={{ color: 'var(--fg-85)' }}>{plan}</span>
          </div>
        )}
        {snapshots && Object.keys(snapshots).length > 0 && (
          <pre className="whitespace-pre-wrap break-all" style={{ color: 'var(--fg-tertiary)', fontSize: '11px', margin: 0 }}>
            {JSON.stringify(snapshots, null, 2)}
          </pre>
        )}
      </div>
    );
  }
  if (sub === 'claude' && typeof quota.windows === 'object' && quota.windows !== null) {
    const windows = quota.windows as Record<string, unknown>;
    const keys = Object.keys(windows);
    if (keys.length === 0) return <p style={{ color: 'var(--fg-tertiary)' }}>无额度数据</p>;
    return (
      <div className="space-y-1">
        {keys.map(k => {
          const value = windows[k];
          if (!value || typeof value !== 'object') return null;
          const window = value as Record<string, unknown>;
          const used = typeof window.limit_percent === 'number'
            ? window.limit_percent
            : typeof window.percent === 'number'
              ? window.percent
              : 0;
          return (
            <div key={k} className="flex items-center justify-between">
              <span style={{ color: 'var(--fg-secondary)' }}>{k}</span>
              <span style={{ color: used >= 80 ? 'var(--accent-red)' : 'var(--accent-green)' }}>{used}%</span>
            </div>
          );
        })}
      </div>
    );
  }
  // fallback
  return (
    <pre className="whitespace-pre-wrap break-all" style={{ color: 'var(--fg-tertiary)', fontSize: '11px', margin: 0 }}>
      {JSON.stringify(quota, null, 2)}
    </pre>
  );
}
