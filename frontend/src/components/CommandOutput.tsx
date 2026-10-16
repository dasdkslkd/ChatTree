import { memo, useCallback, useEffect, useLayoutEffect, useMemo, useRef } from 'react';
import { Virtuoso } from 'react-virtuoso';

export const CommandOutput = memo(function CommandOutput({ stdout, stderr }: { stdout: string; stderr: string }) {
  const lines = useMemo(() => [
    stdout ? `$ stdout\n${stdout}` : '',
    stderr ? `$ stderr\n${stderr}` : '',
  ].filter(Boolean).join('\n').split(/\r\n|\r|\n/), [stdout, stderr]);
  const scrollerRef = useRef<HTMLDivElement | null>(null);
  const autoScrollRef = useRef(true);
  const scrollToBottom = useCallback(() => {
    requestAnimationFrame(() => {
      const scroller = scrollerRef.current;
      if (scroller && autoScrollRef.current) scroller.scrollTop = scroller.scrollHeight;
    });
  }, []);
  useLayoutEffect(() => { scrollToBottom(); }, [lines, scrollToBottom]);
  useEffect(() => {
    const observer = new ResizeObserver(scrollToBottom);
    observer.observe(scrollerRef.current!);
    return () => observer.disconnect();
  }, [scrollToBottom]);

  return (
    <div className="file-preview-code-shell custom-scrollbar">
      <Virtuoso
        className="tc-pre custom-scrollbar scrollbar-visible"
        style={{ padding: 0, fontSize: '12px', lineHeight: '18px', overflowX: 'scroll' }}
        data={lines}
        fixedItemHeight={18}
        scrollerRef={(scroller) => { scrollerRef.current = scroller as HTMLDivElement | null; }}
        totalListHeightChanged={scrollToBottom}
        onScroll={(event) => {
          const scroller = event.currentTarget;
          autoScrollRef.current = scroller.scrollHeight - scroller.scrollTop - scroller.clientHeight <= 48;
        }}
        itemContent={(_index, line) => (
          <pre style={{ height: '18px', margin: 0, padding: '0 8px', font: 'inherit', whiteSpace: 'pre' }}>
            {line}
          </pre>
        )}
      />
    </div>
  );
});
