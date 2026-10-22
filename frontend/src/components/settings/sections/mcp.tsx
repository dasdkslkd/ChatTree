import { useEffect, useState, useCallback } from 'react';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { Label } from '@/components/ui/label';
import { TextTooltip } from '@/components/ui/text-tooltip';
import { InlineConfirmInput, InlineConfirmTextarea } from '@/components/ui/inline-confirm-input';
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
import { Plus, Trash2, Loader2, RefreshCw, Wrench, Link2 } from 'lucide-react';
import { toast } from '@/utils/toast';
import { configApi } from '@/api/config';
import type {
  McpServerConfig,
  McpTransport,
  ToolsConfig,
  ToolInventoryStatus,
} from '@/types/model';
import { normalizeToolsConfig, parseNumber } from '../constants';

const DEFAULT_MCP_SERVER: McpServerConfig = {
  enabled: true,
  transport: 'streamable_http',
  url: 'http://localhost:3001',
  endpoint: 'http://localhost:3001',
  bearer_token: '',
  headers: {},
  command: '',
  args: [],
  stdio_framing: 'jsonl',
  env: {},
  cwd: '',
  timeout: 30,
  startup_timeout: 30,
  tool_call_timeout: 120,
  heartbeat_enabled: true,
  heartbeat_interval: 30,
  auto_start: undefined,
  auto_reconnect: true,
  max_reconnect_attempts: 3,
  http_retries: 2,
  http_retry_backoff: 0.5,
  enabled_tools: null,
  disabled_tools: [],
};

function listToText(value?: string[] | null): string {
  return Array.isArray(value) ? value.join('\n') : '';
}

function textToList(value: string): string[] {
  return value
    .split(/[\n,]/)
    .map(item => item.trim())
    .filter(Boolean);
}

function textToArgs(value: string): string[] {
  const matches = value.match(/"[^"]*"|'[^']*'|\S+/g) || [];
  return matches.map(item => item.replace(/^(['"])(.*)\1$/, '$2')).filter(Boolean);
}

function recordToText(value?: Record<string, string>): string {
  return Object.entries(value || {}).map(([key, val]) => `${key}=${val}`).join('\n');
}

function textToRecord(value: string): Record<string, string> {
  const record: Record<string, string> = {};
  value.split('\n').forEach((line) => {
    const trimmed = line.trim();
    if (!trimmed) return;
    const separator = trimmed.includes('=') ? '=' : ':';
    const index = trimmed.indexOf(separator);
    if (index <= 0) return;
    const key = trimmed.slice(0, index).trim();
    const val = trimmed.slice(index + 1).trim();
    if (key) record[key] = val;
  });
  return record;
}

function commandToString(value?: string | string[]): string {
  if (Array.isArray(value)) return value[0] || '';
  return value || '';
}

function argsToList(server: McpServerConfig): string[] {
  if (Array.isArray(server.args)) return server.args;
  if (Array.isArray(server.command)) return server.command.slice(1);
  return [];
}

export function McpSection() {
  const [toolsForm, setToolsForm] = useState<ToolsConfig>(normalizeToolsConfig());
  const [runtimeStatus, setRuntimeStatus] = useState<ToolInventoryStatus | null>(null);
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [connectingServerId, setConnectingServerId] = useState<string | null>(null);
  const [selectedServerId, setSelectedServerId] = useState<string | null>(null);
  const [addDialogOpen, setAddDialogOpen] = useState(false);
  const [editDialogOpen, setEditDialogOpen] = useState(false);
  const [newServerId, setNewServerId] = useState('');
  const [newServerTransport, setNewServerTransport] = useState<McpTransport>('streamable_http');
  const [deletedServer, setDeletedServer] = useState<{ id: string; config: McpServerConfig } | null>(null);

  const loadRuntimeStatus = useCallback(async () => {
    try {
      const status = await configApi.getMcpStatus();
      setRuntimeStatus(status);
    } catch {
      setRuntimeStatus(null);
    }
  }, []);

  const loadConfig = useCallback(async () => {
    try {
      setLoading(true);
      const data = await configApi.get();
      const normalized = normalizeToolsConfig(data.tools);
      const serverIds = Object.keys(normalized.mcp?.servers || {});
      setToolsForm(normalized);
      setSelectedServerId(current => current && serverIds.includes(current) ? current : null);
      await loadRuntimeStatus();
    } catch {
      toast.error('加载 MCP 配置失败');
    } finally {
      setLoading(false);
    }
  }, [loadRuntimeStatus]);

  useEffect(() => {
    loadConfig();
    const timer = window.setInterval(loadRuntimeStatus, 5000);
    return () => window.clearInterval(timer);
  }, [loadConfig, loadRuntimeStatus]);

  const servers = toolsForm.mcp?.servers || {};
  const serverIds = Object.keys(servers);
  const selectedServer = selectedServerId ? servers[selectedServerId] : null;
  const runtimeByServer = new Map((runtimeStatus?.mcp_servers || []).map(server => [server.name, server]));

  const persistTools = async (next: ToolsConfig): Promise<boolean> => {
    if (saving) return false;
    setSaving(true);
    const previous = toolsForm;
    setToolsForm(next);
    try {
      await configApi.update({ tools: next });
      await loadRuntimeStatus();
      return true;
    } catch (err) {
      setToolsForm(previous);
      toast.error('保存失败: ' + (err instanceof Error ? err.message : ''));
      return false;
    } finally {
      setSaving(false);
    }
  };

  const setMcpEnabled = (enabled: boolean) => {
    void persistTools({
      ...toolsForm,
      mcp: { ...(toolsForm.mcp || {}), enabled },
    });
  };

  const updateServer = (patch: Partial<McpServerConfig>): Promise<boolean> => {
    if (!selectedServerId) return Promise.resolve(false);
    const currentServer = servers[selectedServerId];
    if (!currentServer) return Promise.resolve(false);
    return persistTools({
      ...toolsForm,
      mcp: {
        ...(toolsForm.mcp || {}),
        servers: {
          ...servers,
          [selectedServerId]: { ...DEFAULT_MCP_SERVER, ...currentServer, ...patch },
        },
      },
    });
  };

  const handleOpenAddDialog = () => {
    setNewServerId('');
    setNewServerTransport('streamable_http');
    setAddDialogOpen(true);
  };

  const handleAddServer = async () => {
    const id = newServerId.trim();
    if (!id) { toast.error('请输入 Server ID'); return; }
    if (servers[id]) { toast.error(`Server "${id}" 已存在`); return; }
    const newServer: McpServerConfig = {
      ...DEFAULT_MCP_SERVER,
      transport: newServerTransport,
      url: newServerTransport === 'streamable_http' ? DEFAULT_MCP_SERVER.url : '',
      endpoint: newServerTransport === 'streamable_http' ? DEFAULT_MCP_SERVER.endpoint : '',
      command: newServerTransport === 'stdio' ? 'npx' : '',
      args: newServerTransport === 'stdio' ? ['-y'] : [],
      auto_start: newServerTransport === 'stdio' ? false : true,
    };
    const ok = await persistTools({
      ...toolsForm,
      mcp: {
        ...(toolsForm.mcp || {}),
        enabled: true,
        servers: { ...servers, [id]: newServer },
      },
    });
    if (!ok) return;
    setSelectedServerId(id);
    setEditDialogOpen(true);
    setAddDialogOpen(false);
  };

  const handleDeleteServer = async () => {
    if (!selectedServerId) return;
    const id = selectedServerId;
    const config = servers[id];
    if (!config) return;
    const nextServers = { ...servers };
    delete nextServers[id];
    const ok = await persistTools({
      ...toolsForm,
      mcp: { ...(toolsForm.mcp || {}), servers: nextServers },
    });
    if (!ok) return;
    setDeletedServer({ id, config });
    const nextId = serverIds.find(item => item !== id) || null;
    setSelectedServerId(nextId);
    setEditDialogOpen(false);
  };

  const handleUndoDeleteServer = async () => {
    if (!deletedServer) return;
    const ok = await persistTools({
      ...toolsForm,
      mcp: {
        ...(toolsForm.mcp || {}),
        servers: { ...servers, [deletedServer.id]: deletedServer.config },
      },
    });
    if (ok) setDeletedServer(null);
  };

  const openServerDialog = (id: string) => {
    setSelectedServerId(id);
    setEditDialogOpen(true);
  };

  const handleConnectServer = async (id: string) => {
    try {
      setConnectingServerId(id);
      const status = await configApi.connectMcpServer(id);
      setRuntimeStatus(status);
      const serverStatus = status.mcp_servers.find(server => server.name === id);
      if (serverStatus?.connected) {
        toast.success(`MCP Server "${id}" 已连接`);
      } else {
        toast.error(serverStatus?.error || `MCP Server "${id}" 连接失败`);
      }
    } catch (err) {
      toast.error('连接失败: ' + (err instanceof Error ? err.message : ''));
      await loadRuntimeStatus();
    } finally {
      setConnectingServerId(null);
    }
  };

  const handleDisconnectServer = async (id: string) => {
    try {
      setConnectingServerId(id);
      const status = await configApi.disconnectMcpServer(id);
      setRuntimeStatus(status);
      toast.success(`MCP Server "${id}" 已断开`);
    } catch (err) {
      toast.error('断开失败: ' + (err instanceof Error ? err.message : ''));
      await loadRuntimeStatus();
    } finally {
      setConnectingServerId(null);
    }
  };

  const handleToggleServerConnection = async (id: string) => {
    if (runtimeByServer.get(id)?.connected) {
      await handleDisconnectServer(id);
      return;
    }
    await handleConnectServer(id);
  };

  const getServerStatusView = (id: string, server: McpServerConfig) => {
    const status = runtimeByServer.get(id);
    if (server.enabled === false) {
      return { label: '已禁用', color: 'var(--fg-tertiary)', title: '此 Server 已禁用' };
    }
    if (status?.connected) {
      return { label: '运行中', color: 'var(--accent-green)', title: `运行中，${status.tools_count ?? 0} 个工具` };
    }
    if (status?.error) {
      return { label: '连接失败', color: 'var(--destructive, #ef4444)', title: status.error };
    }
    if (server.transport === 'stdio' && status?.auto_start === false) {
      return { label: '未启动', color: 'var(--fg-tertiary)', title: 'stdio MCP 默认不随 Server 启动，可手动连接' };
    }
    return { label: '未连接', color: 'var(--fg-tertiary)', title: '尚未建立运行时连接' };
  };

  if (loading) {
    return (
      <div className="flex items-center justify-center h-full">
        <Loader2 className="h-5 w-5 animate-spin mr-2" style={{ color: 'var(--icon-accent)' }} />
        <span style={{ color: 'var(--fg-tertiary)' }}>加载中...</span>
      </div>
    );
  }

  return (
    <div className="flex flex-col h-full" style={{ fontFamily: 'var(--font-sans)' }}>
      <div className="flex-shrink-0 px-6 pt-6 pb-4">
        <h1 className="text-2xl font-semibold mb-1" style={{ color: 'var(--fg-85)' }}>MCP</h1>
        <p className="text-sm" style={{ color: 'var(--fg-secondary)' }}>配置 MCP Server 与连接状态；修改自动保存</p>
        {saving && <p className="mt-1 text-xs" style={{ color: 'var(--fg-tertiary)' }}>保存中...</p>}
      </div>

      <div className="flex-1 overflow-hidden px-6 pb-6">
        <div className="flex h-full min-h-0 flex-col gap-4">
          <div className="rounded-xl overflow-hidden" style={{ border: '0.5px solid var(--border)' }}>
            <div className="grid grid-cols-3 gap-4 px-4 py-3">
              <div className="flex items-center justify-between gap-3">
                <div>
                  <div className="text-sm font-medium" style={{ color: 'var(--fg-85)' }}>MCP</div>
                  <div className="text-xs" style={{ color: 'var(--fg-tertiary)' }}>启用 MCP Server 工具</div>
                </div>
                <Switch checked={toolsForm.mcp?.enabled === true} onCheckedChange={setMcpEnabled} disabled={saving} />
              </div>
              <div className="rounded-lg px-3 py-2" style={{ border: '0.5px solid var(--border)' }}>
                <div className="text-xs" style={{ color: 'var(--fg-tertiary)' }}>工具系统</div>
                <div className="mt-1 text-sm font-medium" style={{ color: toolsForm.enabled === false ? 'var(--destructive, #ef4444)' : 'var(--fg-85)' }}>
                  {toolsForm.enabled === false ? '已禁用' : '已启用'}
                </div>
              </div>
              <div className="rounded-lg px-3 py-2" style={{ border: '0.5px solid var(--border)' }}>
                <div className="text-xs" style={{ color: 'var(--fg-tertiary)' }}>连接状态</div>
                <div className="mt-1 text-sm font-medium" style={{ color: 'var(--fg-85)' }}>
                  {(runtimeStatus?.mcp_servers || []).filter(server => server.connected).length} / {serverIds.length} 已连接
                </div>
              </div>
            </div>
          </div>

          {deletedServer && (
            <div
              className="flex items-center justify-between gap-3 rounded-xl px-4 py-2.5 text-sm"
              style={{ background: 'var(--accent-soft)', border: '0.5px solid var(--border)' }}
              role="status"
            >
              <span className="min-w-0 truncate" style={{ color: 'var(--fg-85)' }}>
                已删除「{deletedServer.id}」
              </span>
              <button
                className="hover-row flex-shrink-0 rounded-md px-2 py-1 text-xs font-medium cursor-pointer bg-transparent border-none disabled:cursor-not-allowed disabled:opacity-50"
                style={{ color: 'var(--icon-accent)' }}
                onClick={() => void handleUndoDeleteServer()}
                disabled={saving}
              >
                撤销
              </button>
            </div>
          )}

          <div className="flex min-h-0 flex-1 flex-col rounded-xl overflow-hidden" style={{ border: '0.5px solid var(--border)' }}>
            <div className="flex items-center justify-between px-4 py-2.5" style={{ borderBottom: '0.5px solid var(--border)' }}>
              <span className="text-sm font-medium" style={{ color: 'var(--fg-85)' }}>Servers</span>
              <button
                className="flex h-7 items-center gap-1 rounded-lg border-0 px-2 text-xs disabled:cursor-not-allowed disabled:opacity-50"
                style={{ background: 'var(--bg-button-secondary)', color: 'var(--fg-secondary)' }}
                onClick={handleOpenAddDialog}
                disabled={saving}
              >
                <Plus className="h-3.5 w-3.5" />
                添加
              </button>
            </div>

            <div className="flex-1 overflow-y-auto custom-scrollbar divide-y" style={{ '--tw-divide-color': 'var(--border-light, rgba(255,247,240,0.05))' } as React.CSSProperties}>
              {serverIds.length > 0 ? serverIds.map((id) => {
                const server = servers[id];
                const Icon = server.transport === 'stdio' ? Wrench : Link2;
                const statusView = getServerStatusView(id, server);
                const isConnecting = connectingServerId === id;
                return (
                  <div
                    key={id}
                    className="hover-row flex w-full items-center gap-3 border-0 bg-transparent px-4 py-3 text-left"
                    style={{ color: 'var(--fg-secondary)' }}
                    onClick={() => openServerDialog(id)}
                  >
                    <Icon className="h-4 w-4 flex-shrink-0" style={{ color: 'var(--icon-tertiary)' }} />
                    <div className="min-w-0 flex-1">
                      <div className="truncate text-sm font-medium" style={{ color: 'var(--fg-85)' }}>{id}</div>
                      <div className="truncate text-xs" style={{ color: 'var(--fg-tertiary)' }}>
                        {server.transport === 'stdio'
                          ? [commandToString(server.command), ...argsToList(server)].filter(Boolean).join(' ')
                          : (server.url || server.endpoint || '')}
                      </div>
                    </div>
                    <span className="text-xs px-1.5 py-0.5 rounded" style={{ border: '0.5px solid var(--border)', color: 'var(--fg-tertiary)' }}>
                      {server.transport === 'stdio' ? 'stdio' : 'HTTP'}
                    </span>
                    <TextTooltip content={statusView.title}>
                      <span className="flex items-center gap-1.5 text-xs" style={{ color: 'var(--fg-tertiary)' }}>
                        <span className="h-2 w-2 rounded-full" style={{ background: statusView.color }} />
                        {statusView.label}
                      </span>
                    </TextTooltip>
                    <Button
                      variant="outline"
                      size="sm"
                      className="h-7 px-2 text-xs"
                      disabled={saving || isConnecting || toolsForm.enabled === false || toolsForm.mcp?.enabled !== true || server.enabled === false}
                      onClick={(e) => {
                        e.stopPropagation();
                        handleToggleServerConnection(id);
                      }}
                    >
                      {isConnecting ? <Loader2 className="h-3.5 w-3.5 mr-1 animate-spin" /> : <RefreshCw className="h-3.5 w-3.5 mr-1" />}
                      {runtimeByServer.get(id)?.connected ? '断开' : '连接'}
                    </Button>
                  </div>
                );
              }) : (
                <div className="px-3 py-8 text-center text-xs" style={{ color: 'var(--fg-tertiary)' }}>
                  暂无 MCP Server
                </div>
              )}
            </div>
          </div>
        </div>
      </div>

      <Dialog open={editDialogOpen} onOpenChange={setEditDialogOpen}>
        <DialogContent className="max-w-[760px] max-h-[85vh] overflow-y-auto custom-scrollbar">
          {selectedServer && selectedServerId ? (
            <>
              <DialogHeader>
                <DialogTitle>{selectedServerId}</DialogTitle>
                <DialogDescription>MCP Server 详细配置</DialogDescription>
              </DialogHeader>
              <div className="space-y-5 py-2">
                {(() => {
                  const statusView = getServerStatusView(selectedServerId, selectedServer);
                  const isConnecting = connectingServerId === selectedServerId;
                  return (
                    <div className="flex items-center justify-between rounded-lg px-3 py-2" style={{ border: '0.5px solid var(--border)' }}>
                      <div className="min-w-0">
                        <div className="flex items-center gap-2 text-sm" style={{ color: 'var(--fg-85)' }}>
                          <span className="h-2 w-2 rounded-full" style={{ background: statusView.color }} />
                          {statusView.label}
                        </div>
                        {statusView.title && (
                          <TextTooltip content={statusView.title}>
                            <div className="mt-1 truncate text-xs" style={{ color: 'var(--fg-tertiary)' }}>
                              {statusView.title}
                            </div>
                          </TextTooltip>
                        )}
                      </div>
                      <Button
                        variant="outline"
                        size="sm"
                        disabled={saving || isConnecting || toolsForm.enabled === false || toolsForm.mcp?.enabled !== true || selectedServer.enabled === false}
                        onClick={() => handleToggleServerConnection(selectedServerId)}
                      >
                        {isConnecting ? <Loader2 className="h-4 w-4 mr-1 animate-spin" /> : <RefreshCw className="h-4 w-4 mr-1" />}
                        {runtimeByServer.get(selectedServerId)?.connected ? '断开' : '连接'}
                      </Button>
                    </div>
                  );
                })()}

                <div className="flex items-center justify-between gap-3">
                  <Label>启用此 Server</Label>
                  <div className="flex items-center gap-2">
                    <Switch
                      checked={selectedServer.enabled !== false}
                      onCheckedChange={(checked) => void updateServer({ enabled: checked })}
                      disabled={saving}
                    />
                    <Button variant="ghost" size="sm" className="text-destructive hover:text-destructive" onClick={() => void handleDeleteServer()} disabled={saving}>
                      <Trash2 className="h-4 w-4 mr-1" />
                      删除
                    </Button>
                  </div>
                </div>

                <div className="grid grid-cols-2 gap-4">
                  <div className="space-y-2">
                    <Label>传输类型</Label>
                    <Select
                      value={selectedServer.transport}
                      onValueChange={(value) => {
                        const transport = value as McpTransport;
                        const patch: Partial<McpServerConfig> = { transport };
                        if (transport === 'streamable_http' && !(selectedServer.url || selectedServer.endpoint)) {
                          patch.url = DEFAULT_MCP_SERVER.url;
                          patch.endpoint = DEFAULT_MCP_SERVER.endpoint;
                        }
                        if (transport === 'streamable_http') patch.auto_start = true;
                        if (transport === 'stdio') patch.auto_start = false;
                        if (transport === 'stdio' && !commandToString(selectedServer.command)) {
                          patch.command = 'npx';
                          patch.args = ['-y'];
                        }
                        void updateServer(patch);
                      }}
                      disabled={saving}
                    >
                      <SelectTrigger className="w-full"><SelectValue /></SelectTrigger>
                      <SelectContent>
                        <SelectItem value="streamable_http" textValue="HTTP">HTTP</SelectItem>
                        <SelectItem value="stdio" textValue="stdio">stdio</SelectItem>
                      </SelectContent>
                    </Select>
                  </div>
                  <div className="space-y-2">
                    <Label>工作目录</Label>
                    <InlineConfirmInput
                      value={selectedServer.cwd || ''}
                      onConfirm={(value) => updateServer({ cwd: value })}
                      placeholder="可选"
                      disabled={saving}
                    />
                  </div>
                </div>

                {selectedServer.transport === 'stdio' ? (
                  <div className="grid grid-cols-2 gap-4">
                    <div className="space-y-2">
                      <Label>启动命令</Label>
                      <InlineConfirmInput
                        value={commandToString(selectedServer.command)}
                        onConfirm={(value) => updateServer({ command: value })}
                        placeholder="npx"
                        disabled={saving}
                      />
                    </div>
                    <div className="space-y-2">
                      <Label>stdio framing</Label>
                      <Select
                        value={selectedServer.stdio_framing || 'jsonl'}
                        onValueChange={(value) => void updateServer({ stdio_framing: value as McpServerConfig['stdio_framing'] })}
                        disabled={saving}
                      >
                        <SelectTrigger className="w-full"><SelectValue /></SelectTrigger>
                        <SelectContent>
                          <SelectItem value="content_length" textValue="Content-Length">Content-Length</SelectItem>
                          <SelectItem value="jsonl" textValue="JSONL">JSONL</SelectItem>
                        </SelectContent>
                      </Select>
                    </div>
                    <div className="space-y-2">
                      <Label>启动参数</Label>
                      <InlineConfirmTextarea
                        key={selectedServerId}
                        value={listToText(argsToList(selectedServer))}
                        onConfirm={(value) => updateServer({ args: textToArgs(value) })}
                        className="min-h-[92px] text-sm"
                        placeholder={'-y\n@modelcontextprotocol/server-filesystem\nD:\\Workspace'}
                        disabled={saving}
                      />
                    </div>
                    <div className="col-span-2 space-y-2">
                      <Label>环境变量</Label>
                      <InlineConfirmTextarea
                        key={selectedServerId}
                        value={recordToText(selectedServer.env)}
                        onConfirm={(value) => updateServer({ env: textToRecord(value) })}
                        className="min-h-[86px] text-sm"
                        placeholder={'TOKEN=xxx\nDEBUG=true'}
                        disabled={saving}
                      />
                    </div>
                  </div>
                ) : (
                  <div className="space-y-4">
                    <div className="space-y-2">
                      <Label>URL</Label>
                      <InlineConfirmInput
                        value={selectedServer.url || selectedServer.endpoint || ''}
                        onConfirm={(value) => updateServer({ url: value, endpoint: value })}
                        placeholder="http://localhost:3001"
                        disabled={saving}
                      />
                    </div>
                    <div className="space-y-2">
                      <Label>Bearer Token</Label>
                      <InlineConfirmInput
                        type="password"
                        value={selectedServer.bearer_token || ''}
                        onConfirm={(value) => updateServer({ bearer_token: value })}
                        placeholder="可选"
                        disabled={saving}
                      />
                    </div>
                    <div className="space-y-2">
                      <Label>Header key-value</Label>
                      <InlineConfirmTextarea
                        key={selectedServerId}
                        value={recordToText(selectedServer.headers)}
                        onConfirm={(value) => updateServer({ headers: textToRecord(value) })}
                        className="min-h-[86px] text-sm"
                        placeholder={'X-Api-Key=xxx\nX-Client=ChatTree'}
                        disabled={saving}
                      />
                    </div>
                  </div>
                )}

                <div className="grid grid-cols-3 gap-4">
                  <div className="space-y-2">
                    <Label>请求超时</Label>
                    <InlineConfirmInput type="number" min={1} value={String(selectedServer.timeout ?? 30)} onConfirm={(value) => updateServer({ timeout: parseNumber(value, 30) })} disabled={saving} />
                  </div>
                  <div className="space-y-2">
                    <Label>启动超时</Label>
                    <InlineConfirmInput type="number" min={1} value={String(selectedServer.startup_timeout ?? 30)} onConfirm={(value) => updateServer({ startup_timeout: parseNumber(value, 30) })} disabled={saving} />
                  </div>
                  <div className="space-y-2">
                    <Label>工具超时</Label>
                    <InlineConfirmInput type="number" min={1} value={String(selectedServer.tool_call_timeout ?? 120)} onConfirm={(value) => updateServer({ tool_call_timeout: parseNumber(value, 120) })} disabled={saving} />
                  </div>
                </div>

                <div className="grid grid-cols-2 gap-4">
                  <div className="rounded-lg p-3 space-y-3" style={{ border: '0.5px solid var(--border)' }}>
                    <div className="flex items-center justify-between">
                      <Label>心跳连接</Label>
                      <Switch checked={selectedServer.heartbeat_enabled !== false} onCheckedChange={(checked) => void updateServer({ heartbeat_enabled: checked })} disabled={saving} />
                    </div>
                    <div className="space-y-2">
                      <Label className="text-xs">心跳间隔</Label>
                      <InlineConfirmInput type="number" min={1} value={String(selectedServer.heartbeat_interval ?? 30)} onConfirm={(value) => updateServer({ heartbeat_interval: parseNumber(value, 30) })} disabled={saving} />
                    </div>
                  </div>

                  <div className="rounded-lg p-3 space-y-3" style={{ border: '0.5px solid var(--border)' }}>
                    <div className="flex items-center justify-between">
                      <Label>随 Server 启动</Label>
                      <Switch
                        checked={selectedServer.auto_start ?? selectedServer.transport !== 'stdio'}
                        onCheckedChange={(checked) => void updateServer({ auto_start: checked })}
                        disabled={saving}
                      />
                    </div>
                    <div className="flex items-center justify-between">
                      <Label>自动重连</Label>
                      <Switch checked={selectedServer.auto_reconnect !== false} onCheckedChange={(checked) => void updateServer({ auto_reconnect: checked })} disabled={saving} />
                    </div>
                    <div className="space-y-2">
                      <Label className="text-xs">重连次数</Label>
                      <InlineConfirmInput type="number" min={1} value={String(selectedServer.max_reconnect_attempts ?? 3)} onConfirm={(value) => updateServer({ max_reconnect_attempts: parseNumber(value, 3) })} disabled={saving} />
                    </div>
                  </div>
                </div>

                <div className="grid grid-cols-2 gap-4">
                  <div className="space-y-2">
                    <Label>HTTP 重试次数</Label>
                    <InlineConfirmInput type="number" min={0} value={String(selectedServer.http_retries ?? 2)} onConfirm={(value) => updateServer({ http_retries: parseNumber(value, 2) })} disabled={saving} />
                  </div>
                  <div className="space-y-2">
                    <Label>重试退避秒数</Label>
                    <InlineConfirmInput type="number" min={0} step={0.1} value={String(selectedServer.http_retry_backoff ?? 0.5)} onConfirm={(value) => updateServer({ http_retry_backoff: parseNumber(value, 0.5) })} disabled={saving} />
                  </div>
                </div>

                <div className="grid grid-cols-2 gap-4">
                  <div className="space-y-2">
                    <Label>启用工具</Label>
                    <InlineConfirmTextarea
                      key={selectedServerId}
                      value={listToText(selectedServer.enabled_tools)}
                      onConfirm={(value) => {
                        const list = textToList(value);
                        return updateServer({ enabled_tools: list.length > 0 ? list : null });
                      }}
                      className="min-h-[80px] text-sm"
                      disabled={saving}
                    />
                  </div>
                  <div className="space-y-2">
                    <Label>禁用工具</Label>
                    <InlineConfirmTextarea
                      key={selectedServerId}
                      value={listToText(selectedServer.disabled_tools)}
                      onConfirm={(value) => updateServer({ disabled_tools: textToList(value) })}
                      className="min-h-[80px] text-sm"
                      disabled={saving}
                    />
                  </div>
                </div>
              </div>
              <DialogFooter>
                <Button variant="outline" onClick={() => setEditDialogOpen(false)}>
                  关闭
                </Button>
              </DialogFooter>
            </>
          ) : null}
        </DialogContent>
      </Dialog>

      <Dialog open={addDialogOpen} onOpenChange={setAddDialogOpen}>
        <DialogContent className="max-w-[420px]">
          <DialogHeader>
            <DialogTitle>添加 MCP Server</DialogTitle>
          </DialogHeader>
          <div className="space-y-4 py-2">
            <div className="space-y-2">
              <Label>Server ID</Label>
              <Input value={newServerId} onChange={(e) => setNewServerId(e.target.value)} placeholder="filesystem" />
            </div>
            <div className="space-y-2">
              <Label>传输类型</Label>
              <Select value={newServerTransport} onValueChange={(value) => setNewServerTransport(value as McpTransport)}>
                <SelectTrigger><SelectValue /></SelectTrigger>
                <SelectContent>
                  <SelectItem value="streamable_http" textValue="HTTP">HTTP</SelectItem>
                  <SelectItem value="stdio" textValue="stdio">stdio</SelectItem>
                </SelectContent>
              </Select>
            </div>
          </div>
          <DialogFooter>
            <Button variant="outline" onClick={() => setAddDialogOpen(false)}>取消</Button>
            <Button onClick={() => void handleAddServer()} disabled={saving}>
              {saving && <Loader2 className="h-4 w-4 mr-1 animate-spin" />}
              添加
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </div>
  );
}
