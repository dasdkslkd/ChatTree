import { useEffect, useRef, useState } from 'react';
import { ChevronLeft, ChevronRight, Download, Minus, Plus, RotateCw, Search, X } from 'lucide-react';
import type { PDFDocumentLoadingTask } from 'pdfjs-dist';
import type { EventBus, PDFViewer } from 'pdfjs-dist/web/pdf_viewer.mjs';
import workerUrl from 'pdfjs-dist/build/pdf.worker.min.mjs?url';
import { Button } from './ui/button';
import { TextTooltip } from './ui/text-tooltip';
import './PdfPreview.css';

export function PdfPreview({ blob, url, name, visible }: {
  blob: Blob; url: string; name: string; visible: boolean;
}) {
  const containerRef = useRef<HTMLDivElement>(null);
  const viewerRef = useRef<PDFViewer | null>(null);
  const eventBusRef = useRef<EventBus | null>(null);
  const searchRef = useRef<HTMLInputElement>(null);
  const [message, setMessage] = useState<string | null>('正在加载文档…');
  const [page, setPage] = useState(1);
  const [pageCount, setPageCount] = useState(0);
  const [scale, setScale] = useState('page-width');
  const [searchOpen, setSearchOpen] = useState(false);
  const [query, setQuery] = useState('');
  const [matches, setMatches] = useState({ current: 0, total: 0 });
  const [passwordRequest, setPasswordRequest] = useState<{ update: (password: string) => void; incorrect: boolean } | null>(null);

  useEffect(() => {
    const container = containerRef.current!;
    const controller = new AbortController();
    let loadingTask: PDFDocumentLoadingTask | undefined;
    let resizeObserver: ResizeObserver | undefined;
    let viewer: PDFViewer | undefined;
    setMessage('正在加载文档…');
    setPageCount(0);
    setPage(1);
    setQuery('');
    setMatches({ current: 0, total: 0 });
    setPasswordRequest(null);

    void (async () => {
      // 阅读器依赖核心库初始化；工作线程、字体和字符映射均随应用本地打包。
      const pdfjs = await import('pdfjs-dist');
      const { EventBus, PDFViewer, PDFLinkService, PDFFindController, DownloadManager } = await import('pdfjs-dist/web/pdf_viewer.mjs');
      await import('pdfjs-dist/web/pdf_viewer.css');
      if (controller.signal.aborted) return;
      pdfjs.GlobalWorkerOptions.workerSrc = workerUrl;
      const eventBus = new EventBus();
      const linkService = new PDFLinkService({ eventBus, externalLinkTarget: 2 });
      const findController = new PDFFindController({ eventBus, linkService });
      const options = { container, eventBus, linkService, findController,
        downloadManager: new DownloadManager(), imageResourcesPath: '/assets/pdfjs/images/',
        abortSignal: controller.signal };
      viewer = new PDFViewer(options);
      viewerRef.current = viewer;
      eventBusRef.current = eventBus;
      linkService.setViewer(viewer);
      eventBus.on('pagesinit', () => {
        viewer!.currentScaleValue = 'page-width';
        setPageCount(viewer!.pagesCount);
        setMessage(null);
      }, { signal: controller.signal });
      eventBus.on('pagechanging', ({ pageNumber }: { pageNumber: number }) => setPage(pageNumber), { signal: controller.signal });
      eventBus.on('scalechanging', ({ scale, presetValue }: { scale: number; presetValue?: string }) => {
        setScale(presetValue || String(scale));
      }, { signal: controller.signal });
      eventBus.on('updatefindmatchescount', ({ matchesCount }: { matchesCount: typeof matches }) => setMatches(matchesCount), { signal: controller.signal });
      eventBus.on('updatefindcontrolstate', ({ matchesCount }: { matchesCount: typeof matches }) => setMatches(matchesCount), { signal: controller.signal });
      eventBus.on('pagerendered', ({ error }: { error?: unknown }) => {
        if (error) setMessage('此页渲染失败，请在系统应用中打开查看。');
      }, { signal: controller.signal });
      resizeObserver = new ResizeObserver(() => {
        if (!container.clientWidth || !viewer?.pagesCount) return;
        const preset = viewer.currentScaleValue;
        if (Number.isNaN(Number(preset))) viewer.currentScaleValue = preset;
        viewer.update();
      });
      resizeObserver.observe(container);
      const data = await blob.arrayBuffer();
      if (controller.signal.aborted) return;
      loadingTask = pdfjs.getDocument({ data, cMapUrl: '/assets/pdfjs/cmaps/', cMapPacked: true,
        standardFontDataUrl: '/assets/pdfjs/standard_fonts/', wasmUrl: '/assets/pdfjs/wasm/' });
      loadingTask.onPassword = (update: (password: string) => void, reason: number) => {
        setPasswordRequest({ update, incorrect: reason === pdfjs.PasswordResponses.INCORRECT_PASSWORD });
        setMessage(null);
      };
      const pdf = await loadingTask.promise;
      if (controller.signal.aborted) return;
      setPasswordRequest(null);
      linkService.setDocument(pdf);
      viewer.setDocument(pdf);
    })().catch(() => {
      if (!controller.signal.aborted) setMessage('无法预览此文档，文件可能已损坏或格式不受支持。');
    });

    return () => {
      controller.abort();
      resizeObserver?.disconnect();
      viewer?.setDocument(null);
      viewerRef.current = null;
      eventBusRef.current = null;
      void loadingTask?.destroy();
    };
  }, [blob]);

  useEffect(() => { if (visible) viewerRef.current?.update(); }, [visible]);
  useEffect(() => { if (searchOpen) searchRef.current?.focus(); }, [searchOpen]);

  const find = (value: string, again = false, backwards = false) => {
    setQuery(value);
    eventBusRef.current?.dispatch('find', { type: again ? 'again' : '', query: value,
      caseSensitive: false, entireWord: false, highlightAll: true, findPrevious: backwards, matchDiacritics: false });
  };
  const goToPage = (value: number) => {
    if (viewerRef.current && Number.isInteger(value)) {
      viewerRef.current.currentPageNumber = Math.max(1, Math.min(pageCount, value));
    }
  };

  return <div className="pdf-preview" aria-label={`文档预览：${name}`} onKeyDown={(event) => {
    if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === 'f') {
      event.preventDefault(); event.stopPropagation(); setSearchOpen(true); searchRef.current?.focus();
    }
    if (event.key === 'Escape' && searchOpen) { setSearchOpen(false); eventBusRef.current?.dispatch('findbarclose', {}); }
  }}>
    <div className="pdf-toolbar" role="toolbar" aria-label="文档阅读工具">
      <TextTooltip content="上一页"><Button size="icon-xs" variant="ghost" aria-label="上一页" disabled={page <= 1 || !pageCount} onClick={() => goToPage(page - 1)}><ChevronLeft /></Button></TextTooltip>
      <input key={page} className="pdf-page-number" aria-label="页码" type="number" min={1} max={pageCount || 1} defaultValue={page} disabled={!pageCount}
        onFocus={(event) => event.currentTarget.select()} onBlur={(event) => { goToPage(Number(event.currentTarget.value)); event.currentTarget.value = String(viewerRef.current?.currentPageNumber || page); }}
        onKeyDown={(event) => { if (event.key === 'Enter') event.currentTarget.blur(); }} />
      <span className="whitespace-nowrap tabular-nums">/ {pageCount || '—'}</span>
      <TextTooltip content="下一页"><Button size="icon-xs" variant="ghost" aria-label="下一页" disabled={!pageCount || page >= pageCount} onClick={() => goToPage(page + 1)}><ChevronRight /></Button></TextTooltip>
      <span className="pdf-toolbar-divider" />
      <TextTooltip content="缩小"><Button size="icon-xs" variant="ghost" aria-label="缩小" disabled={!pageCount} onClick={() => viewerRef.current?.decreaseScale()}><Minus /></Button></TextTooltip>
      <select aria-label="缩放" value={scale} disabled={!pageCount} onChange={(event) => { if (viewerRef.current) viewerRef.current.currentScaleValue = event.target.value; }}>
        <option value="page-width">适合宽度</option><option value="page-fit">适合整页</option>
        {![0.5, 0.75, 1, 1.25, 1.5, 2, 3, 4].includes(Number(scale)) && !Number.isNaN(Number(scale)) && <option value={scale}>{Math.round(Number(scale) * 100)}%</option>}
        {[0.5, 0.75, 1, 1.25, 1.5, 2, 3, 4].map((value) => <option key={value} value={value}>{value * 100}%</option>)}
      </select>
      <TextTooltip content="放大"><Button size="icon-xs" variant="ghost" aria-label="放大" disabled={!pageCount} onClick={() => viewerRef.current?.increaseScale()}><Plus /></Button></TextTooltip>
      <TextTooltip content="顺时针旋转"><Button size="icon-xs" variant="ghost" aria-label="顺时针旋转" disabled={!pageCount} onClick={() => { const viewer = viewerRef.current; if (viewer) viewer.pagesRotation = (viewer.pagesRotation + 90) % 360; }}><RotateCw /></Button></TextTooltip>
      <TextTooltip content="查找文字"><Button size="icon-xs" variant="ghost" aria-label="查找文字" disabled={!pageCount} aria-pressed={searchOpen} onClick={() => { setSearchOpen(!searchOpen); if (searchOpen) eventBusRef.current?.dispatch('findbarclose', {}); }}><Search /></Button></TextTooltip>
      <TextTooltip content="下载文档"><Button size="icon-xs" variant="ghost" asChild><a href={url} download={name} aria-label="下载文档"><Download /></a></Button></TextTooltip>
    </div>
    <div className="relative min-h-0 flex-1">
      {searchOpen && <div className="pdf-search" role="search">
        <input ref={searchRef} aria-label="查找文档文字" placeholder="查找文字" value={query} onChange={(event) => find(event.target.value)}
          onKeyDown={(event) => { if (event.key === 'Enter') { event.preventDefault(); find(query, true, event.shiftKey); } }} />
        <span aria-live="polite" className="whitespace-nowrap tabular-nums">{matches.current}/{matches.total}</span>
        <Button size="icon-xs" variant="ghost" aria-label="上一个匹配" onClick={() => find(query, true, true)}><ChevronLeft /></Button>
        <Button size="icon-xs" variant="ghost" aria-label="下一个匹配" onClick={() => find(query, true)}><ChevronRight /></Button>
        <Button size="icon-xs" variant="ghost" aria-label="关闭查找" onClick={() => { setSearchOpen(false); eventBusRef.current?.dispatch('findbarclose', {}); }}><X /></Button>
      </div>}
      <div ref={containerRef} className="pdf-scroll custom-scrollbar" tabIndex={0}><div className="pdfViewer" /></div>
      {message && <div role="status" className="pdf-status">{message}</div>}
      {passwordRequest && <form className="pdf-status" onSubmit={(event) => {
        event.preventDefault(); passwordRequest.update(String(new FormData(event.currentTarget).get('password'))); setPasswordRequest(null); setMessage('正在加载文档…');
      }}><label>{passwordRequest.incorrect ? '密码不正确，请重试' : '此文档需要密码'}<input className="ml-2 rounded border px-2 py-1" name="password" type="password" aria-label="文档密码" autoFocus required /></label><Button size="xs" className="ml-2" type="submit">打开</Button></form>}
    </div>
  </div>;
}
