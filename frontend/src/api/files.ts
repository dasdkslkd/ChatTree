import { apiClient } from './client';

export interface OpenFileResponse {
  path: string;
}

export interface FileEntry {
  name: string;
  type: 'dir' | 'file';
  size: number;
}

export interface ListDirectoryResponse {
  path: string;
  entries: FileEntry[];
}

export interface FileContentResponse {
  path: string;
  size: number;
  binary: boolean;
  truncated: boolean;
  content: string;
}

export interface WorkspaceDiffResponse {
  path: string;
  is_git_repository: boolean;
  patch: string;
}

export const filesApi = {
  info: async (path: string): Promise<{ path: string; type: FileEntry['type'] }> =>
    (await apiClient.get('/files/info', { params: { path } })).data,
  preview: async (path: string, etag?: string, signal?: AbortSignal): Promise<{ blob: Blob | null; etag?: string }> => {
    const response = await apiClient.get<ArrayBuffer>('/files/preview', {
      params: { path }, signal, responseType: 'arraybuffer',
      headers: etag ? { 'If-None-Match': etag } : undefined,
      validateStatus: (status) => (status >= 200 && status < 300) || status === 304,
      // 二进制成功响应仍走统一的结构化错误处理。
      transformResponse: [(data, headers) => headers['content-type']?.includes('application/json')
        ? JSON.parse(new TextDecoder().decode(data)) : data],
    });
    return {
      blob: response.status === 304 ? null : new Blob([response.data], { type: response.headers['content-type'] }),
      etag: response.headers.etag,
    };
  },
  diff: async (path: string): Promise<WorkspaceDiffResponse> => {
    const response = await apiClient.get('/files/diff', { params: { path } });
    return response.data;
  },
  // 用系统默认软件打开本地文件或目录
  open: async (path: string): Promise<OpenFileResponse> => {
    const response = await apiClient.post('/files/open', { path });
    return response.data;
  },
  // 列出目录内容（单层，供文件树懒加载）
  list: async (path: string, signal?: AbortSignal): Promise<ListDirectoryResponse> => {
    const response = await apiClient.get('/files/list', { params: { path }, signal });
    return response.data;
  },
  // 读取文本文件内容；二进制/超长时只返回元信息
  content: async (path: string, signal?: AbortSignal): Promise<FileContentResponse> => {
    const response = await apiClient.get('/files/content', { params: { path }, signal });
    return response.data;
  },
  // 在系统文件管理器中定位显示
  reveal: async (path: string): Promise<OpenFileResponse> => {
    const response = await apiClient.post('/files/reveal', { path });
    return response.data;
  },
  // 重命名文件或目录
  rename: async (path: string, newName: string): Promise<OpenFileResponse> => {
    const response = await apiClient.post('/files/rename', { path, new_name: newName });
    return response.data;
  },
  // 删除文件或目录
  delete: async (path: string): Promise<OpenFileResponse> => {
    const response = await apiClient.post('/files/delete', { path });
    return response.data;
  },
};
