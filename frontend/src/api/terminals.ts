import { apiClient } from './client';
import { leaseGuardedFetch } from './leaseFetch';
import { parseSseResponse } from './runs';

export interface TerminalSession {
  id: string;
  name: string;
  cwd: string;
  pid: number;
  cols: number;
  rows: number;
  status: 'running' | 'exited';
  exit_code: number | null;
  error: string | null;
}

export type TerminalEvent =
  | { type: 'output'; sequence: number; data: string; replay: boolean }
  | { type: 'reset'; sequence: number }
  | { type: 'exit'; exit_code: number | null; error: string | null }
  | { type: 'heartbeat' };

const path = (id: string) => `/terminals/${encodeURIComponent(id)}`;

export const terminalsApi = {
  list: async (): Promise<TerminalSession[]> => (await apiClient.get('/terminals')).data,
  create: async (cwd?: string): Promise<TerminalSession> => (await apiClient.post('/terminals', { cwd })).data,
  rename: async (id: string, name: string): Promise<TerminalSession> => (await apiClient.patch(path(id), { name })).data,
  close: async (id: string): Promise<void> => { await apiClient.delete(path(id)); },
  input: async (id: string, data: string): Promise<void> => { await apiClient.post(`${path(id)}/input`, { data }); },
  resize: async (id: string, cols: number, rows: number): Promise<void> => {
    await apiClient.post(`${path(id)}/size`, { cols, rows });
  },
  events: async function* (id: string, after: number, signal: AbortSignal): AsyncGenerator<TerminalEvent> {
    const response = await leaseGuardedFetch(`${path(id)}/events?after=${after}`, { signal });
    for await (const event of parseSseResponse(response)) yield event as TerminalEvent;
  },
};

/** 串行发送按键和粘贴，保证慢连接上也不会乱序；失败的输入不能自动重发。 */
export function terminalInputQueue(send: (data: string) => Promise<void>, failed: (error: unknown) => void) {
  let pending = '';
  let sending = false;
  let closed = false;
  const flush = async () => {
    if (sending || closed) return;
    sending = true;
    try {
      while (pending && !closed) {
        const chunk = pending.slice(0, 32768);
        pending = pending.slice(chunk.length);
        await send(chunk);
      }
    } catch (error) {
      closed = true;
      pending = '';
      failed(error);
    } finally {
      sending = false;
    }
  };
  return {
    push(data: string) { if (!closed) { pending += data; void flush(); } },
    close() { closed = true; pending = ''; },
  };
}
