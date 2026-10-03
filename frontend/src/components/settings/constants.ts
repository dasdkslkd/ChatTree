import type { ToolsConfig } from '@/types/model';

// 与后端 config.json 默认值保持一致；运行时以前端加载到的 config.json 值为准。
export const DEFAULT_WAIT_AGENT_TIMEOUT_SECONDS = 900; // 15 分钟
// 与后端 tools.builtin.code.shell_initial_wait_seconds 默认值保持一致。
export const DEFAULT_SHELL_INITIAL_WAIT_SECONDS = 900; // 15 分钟

export const DEFAULT_TOOLS_CONFIG: ToolsConfig = {
  enabled: true,
  max_result_length: 8000,
  default_permission_mode: 'auto_approve',
  default_multi_agent_mode: 'explicit_request_only',
  wait_agent_timeout_seconds: DEFAULT_WAIT_AGENT_TIMEOUT_SECONDS,
  builtin: {
    enabled: true,
    exposure: 'coding',
    code: {
      enabled: true,
      shell_initial_wait_seconds: DEFAULT_SHELL_INITIAL_WAIT_SECONDS,
    },
  },
  web_search: {
    enabled: true,
    searxng: {
      searxng_url: 'http://localhost:8888',
      language: 'zh-CN',
      max_results: 10,
      timeout: 15,
    },
  },
  mcp: {
    enabled: false,
    servers: {},
  },
};

export function normalizeToolsConfig(raw?: ToolsConfig): ToolsConfig {
  return {
    ...DEFAULT_TOOLS_CONFIG,
    ...(raw || {}),
    builtin: {
      ...(DEFAULT_TOOLS_CONFIG.builtin || {}),
      ...(raw?.builtin || {}),
      code: {
        ...(DEFAULT_TOOLS_CONFIG.builtin?.code || {}),
        ...(raw?.builtin?.code || {}),
      },
    },
    web_search: {
      ...(DEFAULT_TOOLS_CONFIG.web_search || {}),
      ...(raw?.web_search || {}),
      searxng: {
        ...(DEFAULT_TOOLS_CONFIG.web_search?.searxng || {}),
        ...(raw?.web_search?.searxng || {}),
      },
    },
    mcp: {
      ...(DEFAULT_TOOLS_CONFIG.mcp || {}),
      ...(raw?.mcp || {}),
      servers: { ...(raw?.mcp?.servers || {}) },
    },
  };
}

export function parseNumber(value: string, fallback: number): number {
  const parsed = Number(value);
  return Number.isFinite(parsed) ? parsed : fallback;
}
