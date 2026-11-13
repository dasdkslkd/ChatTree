import { useEffect, useState } from 'react';
import type { PptxViewer } from '@aiden0z/pptx-renderer';

// 文档样式与应用隔离；只允许内嵌资源，不运行文档脚本或加载外部资源。
const previewDocument = `<!doctype html><html><head><meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; script-src 'none'; base-uri 'none'; form-action 'none'; style-src 'unsafe-inline'; img-src data: blob:; font-src data: blob:; media-src data: blob:;">
<style>
html, body { margin: 0; min-height: 100%; background: #e8e8e8; color: #111; }
body { font-family: Arial, 'Microsoft YaHei', sans-serif; }
.docx-wrapper { padding: 16px !important; background: transparent !important; }
section.docx { margin-bottom: 16px !important; }
</style></head><body></body></html>`;

export function OfficePreview({ blob, kind, name, visible }: {
  blob: Blob; kind: 'docx' | 'pptx'; name: string; visible: boolean;
}) {
  const [frameDocument, setFrameDocument] = useState<Document | null>(null);
  const [message, setMessage] = useState<string | null>('正在渲染文档...');

  useEffect(() => {
    if (!frameDocument) return;
    const controller = new AbortController();
    const container = frameDocument.createElement('div');
    frameDocument.body.replaceChildren(container);
    let viewer: PptxViewer | undefined;
    let resizeObserver: ResizeObserver | undefined;
    setMessage('正在渲染文档...');

    void (async () => {
      const bytes = await blob.arrayBuffer();
      if (kind === 'docx') {
        const { renderAsync } = await import('docx-preview');
        if (controller.signal.aborted) return;
        await renderAsync(bytes, container, undefined, {
          renderAltChunks: false, useBase64URL: true, ignoreLastRenderedPageBreak: false,
        });
        if (controller.signal.aborted) return;
        const fitPages = () => {
          for (const page of container.querySelectorAll<HTMLElement>('section.docx')) {
            page.style.zoom = String(Math.min(1, Math.max(1, frameDocument.documentElement.clientWidth - 32) / page.offsetWidth));
          }
        };
        resizeObserver = new ResizeObserver(fitPages);
        resizeObserver.observe(frameDocument.documentElement);
        fitPages();
      } else {
        const { PptxViewer, RECOMMENDED_ZIP_LIMITS } = await import('@aiden0z/pptx-renderer');
        if (controller.signal.aborted) return;
        viewer = new PptxViewer(container, {
          externalMedia: 'block', zipLimits: RECOMMENDED_ZIP_LIMITS,
          scrollContainer: frameDocument.documentElement,
        });
        await viewer.open(bytes, { signal: controller.signal, listOptions: { windowed: true } });
      }
      if (!controller.signal.aborted) setMessage(null);
    })().catch(() => {
      if (!controller.signal.aborted) {
        viewer?.destroy();
        setMessage('无法预览此文档，文件可能已损坏或内容不受支持。');
      }
    });

    return () => {
      controller.abort();
      viewer?.destroy();
      resizeObserver?.disconnect();
      container.remove();
    };
  }, [blob, kind, frameDocument]);

  useEffect(() => {
    const pauseWhenHidden = () => {
      if (!visible || document.hidden) {
        frameDocument?.querySelectorAll<HTMLMediaElement>('audio, video').forEach((media) => media.pause());
      }
    };
    pauseWhenHidden();
    document.addEventListener('visibilitychange', pauseWhenHidden);
    return () => document.removeEventListener('visibilitychange', pauseWhenHidden);
  }, [visible, frameDocument]);

  return <div className="relative flex min-h-0 flex-1 flex-col">
    {message && <div role="status" className="absolute inset-0 p-4 text-sm" style={{ color: 'var(--fg-secondary)' }}>{message}</div>}
    {/* Chromium 的画布绘制需要脚本许可；文档脚本仍由内容安全策略禁止。 */}
    <iframe srcDoc={previewDocument} sandbox="allow-same-origin allow-scripts" aria-label={`文档预览：${name}`}
      className={`min-h-0 w-full flex-1 border-0 ${message ? 'invisible' : ''}`}
      onLoad={(event) => setFrameDocument(event.currentTarget.contentDocument)} />
  </div>;
}
