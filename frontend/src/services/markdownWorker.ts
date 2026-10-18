import type { ParsedMarkdown } from '../utils/markdownParser';

let worker: Worker | null = null;
let busy = false;
let timer: ReturnType<typeof setTimeout> | null = null;
let nextDispatchAt = 0;
let nextId = 0;
const clients = new Map<number, (result: ParsedMarkdown | Error) => void>();
const pending = new Map<number, string>();

function dispatch() {
  if (busy || timer !== null || pending.size === 0) return;
  const delay = nextDispatchAt - performance.now();
  if (delay > 0) {
    timer = setTimeout(() => { timer = null; dispatch(); }, delay);
    return;
  }
  const [id, source] = pending.entries().next().value!;
  pending.delete(id);
  busy = true;
  // 合并解析和后续整段布局；活动正文公平分享每秒最多 10 次更新。
  nextDispatchAt = performance.now() + 100;
  worker!.postMessage({ id, source });
}

export function createMarkdownParser(onParsed: (result: ParsedMarkdown | Error) => void) {
  const id = nextId++;
  clients.set(id, onParsed);
  if (!worker) {
    worker = new Worker(new URL('./markdown.worker.ts', import.meta.url), { type: 'module' });
    worker.onmessage = ({ data }: MessageEvent<ParsedMarkdown & { id: number }>) => {
      busy = false;
      if (pending.get(data.id) === data.source) pending.delete(data.id);
      clients.get(data.id)?.(data);
      dispatch();
    };
    worker.onerror = (event) => {
      const error = new Error(event.message);
      for (const client of clients.values()) client(error);
    };
  }
  return {
    update(source: string) {
      // 每个正文只保留最新待解析版本，共用一个工作线程，按入队顺序轮转。
      pending.set(id, source);
      dispatch();
    },
    dispose() {
      clients.delete(id);
      pending.delete(id);
      if (clients.size === 0) {
        if (timer !== null) clearTimeout(timer);
        timer = null;
        nextDispatchAt = 0;
        worker!.terminate();
        worker = null;
        busy = false;
      }
    },
  };
}
