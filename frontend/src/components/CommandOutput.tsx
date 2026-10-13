import { memo, useMemo } from 'react';
import { Virtuoso } from 'react-virtuoso';

export const CommandOutput = memo(function CommandOutput({ stdout, stderr }: { stdout: string; stderr: string }) {
  const lines = useMemo(() => [
    stdout ? `$ stdout\n${stdout}` : '',
    stderr ? `$ stderr\n${stderr}` : '',
  ].filter(Boolean).join('\n').split(/\r\n|\r|\n/), [stdout, stderr]);

  return (
    <div className="file-preview-code-shell custom-scrollbar">
      <Virtuoso
        className="tc-pre custom-scrollbar scrollbar-visible"
        style={{ padding: 0, fontSize: '12px', lineHeight: '18px' }}
        data={lines}
        fixedItemHeight={18}
        itemContent={(_index, line) => (
          <pre style={{ height: '18px', margin: 0, padding: '0 8px', font: 'inherit', whiteSpace: 'pre' }}>
            {line}
          </pre>
        )}
      />
    </div>
  );
});
