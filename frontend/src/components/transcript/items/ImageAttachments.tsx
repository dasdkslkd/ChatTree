import { useEffect, useState } from 'react';
import { Loader2 } from 'lucide-react';
import { Dialog, DialogContent, DialogHeader, DialogTitle } from '@/components/ui/dialog';
import { conversationApi } from '../../../api/conversation';
import type { AttachmentReference } from '../../../types/message';

export function ImageAttachments({ conversationId, images }: {
  conversationId: string;
  images: AttachmentReference[];
}) {
  const [urls, setUrls] = useState<Record<string, string>>({});
  const [errors, setErrors] = useState<Record<string, boolean>>({});
  const [preview, setPreview] = useState<AttachmentReference | null>(null);
  const imageIds = images.map(ref => ref.blob.blob_id).join(',');
  useEffect(() => {
    const objectUrls: string[] = [];
    let cancelled = false;
    setUrls({});
    setErrors({});
    for (const id of imageIds.split(',').filter(Boolean)) {
      conversationApi.fetchAttachmentBlob(conversationId, id).then(blob => {
        if (cancelled) return;
        const url = URL.createObjectURL(blob);
        objectUrls.push(url);
        setUrls(previous => ({ ...previous, [id]: url }));
      }).catch(() => {
        if (!cancelled) setErrors(previous => ({ ...previous, [id]: true }));
      });
    }
    return () => {
      cancelled = true;
      objectUrls.forEach(url => URL.revokeObjectURL(url));
    };
  }, [conversationId, imageIds]);

  return (
    <>
      <div className="flex flex-wrap gap-1.5">
        {images.map((ref, index) => {
          const id = ref.blob.blob_id;
          return (
            <button key={`${id}:${index}`} type="button" onClick={() => setPreview(ref)}
              aria-label={`预览图片：${ref.filename}`}
              className="rounded-md overflow-hidden hover:opacity-80 transition-opacity"
              style={{ border: '0.5px solid color-mix(in srgb, var(--icon-accent) 28%, transparent)' }}>
              {urls[id] ? (
                <img src={urls[id]} alt={ref.filename} className="h-20 max-w-[160px] object-cover" />
              ) : (
                <span className="h-20 w-20 flex items-center justify-center text-xs">
                  {errors[id] ? '图片加载失败' : <Loader2 className="h-4 w-4 animate-spin" />}
                </span>
              )}
            </button>
          );
        })}
      </div>
      <Dialog open={preview !== null} onOpenChange={open => { if (!open) setPreview(null); }}>
        <DialogContent className="sm:max-w-3xl max-h-[80vh] flex flex-col">
          <DialogHeader><DialogTitle className="truncate">{preview?.filename}</DialogTitle></DialogHeader>
          <div className="overflow-auto min-h-0">
            {preview && urls[preview.blob.blob_id] ? (
              <img src={urls[preview.blob.blob_id]} alt={preview.filename} className="max-w-full" />
            ) : preview && errors[preview.blob.blob_id] ? (
              <p className="text-sm text-destructive">图片加载失败</p>
            ) : <Loader2 className="h-5 w-5 animate-spin" />}
          </div>
        </DialogContent>
      </Dialog>
    </>
  );
}
