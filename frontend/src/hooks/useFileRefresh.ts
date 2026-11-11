import { useCallback, useEffect, useRef } from 'react';

/** 文件面板只同步可见内容；请求完成后再安排下一次，隐藏或切换时取消旧请求。 */
export function useFileRefresh(load: (signal: AbortSignal) => Promise<void>, enabled: boolean) {
  const refreshRef = useRef(() => {});

  useEffect(() => {
    let controller: AbortController | null = null;
    let timer: ReturnType<typeof setTimeout> | undefined;
    const stop = () => {
      clearTimeout(timer);
      controller?.abort();
    };
    const refresh = async () => {
      stop();
      if (!enabled || document.hidden) return;
      const request = new AbortController();
      controller = request;
      try {
        await load(request.signal);
      } finally {
        if (!request.signal.aborted) timer = setTimeout(refresh, 2000);
      }
    };
    const onVisibilityChange = () => { void refresh(); };
    refreshRef.current = onVisibilityChange;
    void refresh();
    document.addEventListener('visibilitychange', onVisibilityChange);
    return () => {
      stop();
      refreshRef.current = () => {};
      document.removeEventListener('visibilitychange', onVisibilityChange);
    };
  }, [load, enabled]);

  return useCallback(() => refreshRef.current(), []);
}
