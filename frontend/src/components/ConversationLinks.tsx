import { useRef, useState, type ComponentProps, type MouseEvent } from 'react';
import { createPortal } from 'react-dom';
import { ExternalLink, FolderOpen, PanelRightOpen } from 'lucide-react';
import { toast } from '@/utils/toast';
import { filesApi } from '../api/files';
import { ChatTreeApiError, getApiErrorMessage } from '../api/errors';
import { useConversationStore } from '../store/conversationStore';
import { FILE_LINK_PREFIX, resolveFileLink } from '../utils/fileLinkDetection';
import { FileContextMenu } from './FileContextMenu';

export interface SidebarTarget {
  type: 'file' | 'dir' | 'web';
  path: string;
}

type Link = { type: 'local' | 'web' | 'mail'; path: string };

function openExternal(link: Link) {
  if (link.type === 'local') void filesApi.open(link.path).catch(error => toast.error(getApiErrorMessage(error, '打开文件失败')));
  else window.open(link.path, '_blank', 'noopener,noreferrer');
}

function transcriptLink(event: MouseEvent): Link | null {
  const anchor = event.target instanceof Element && event.target.closest<HTMLAnchorElement>('.transcript-list a[href]');
  if (!anchor || anchor.hasAttribute('download')) return null;
  const href = anchor.getAttribute('href')!;
  if (href.startsWith(FILE_LINK_PREFIX)) {
    const { workspace } = useConversationStore.getState().currentConversation ?? {};
    try {
      return { type: 'local', path: resolveFileLink(decodeURIComponent(href.slice(FILE_LINK_PREFIX.length)),
        workspace?.cwd || workspace?.workspace_roots?.[0]) };
    } catch { return null; }
  }
  if (/^(https?:)?\/\//i.test(href) && /^https?:$/.test(anchor.protocol)) return { type: 'web', path: anchor.href };
  if (/^mailto:/i.test(href)) return { type: 'mail', path: anchor.href };
  return null;
}

export function ConversationLinks({ onPreview, children, ...props }: ComponentProps<'div'> & {
  onPreview: (target: SidebarTarget, conversationId: string) => void;
}) {
  const [menu, setMenu] = useState<{ link: Link; x: number; y: number } | null>(null);
  const sequence = useRef(0);
  const preview = async (link: Link) => {
    const id = useConversationStore.getState().currentConversation?.id;
    if (!id || link.type === 'mail') return;
    const ticket = ++sequence.current;
    try {
      const target: SidebarTarget = link.type === 'web' ? { type: 'web', path: link.path } : await filesApi.info(link.path);
      if (ticket === sequence.current && id === useConversationStore.getState().currentConversation?.id) onPreview(target, id);
    } catch (error) {
      if (ticket !== sequence.current || id !== useConversationStore.getState().currentConversation?.id) return;
      if (error instanceof ChatTreeApiError && error.code === 'file_outside_workspace') {
        toast.error('文件不在工作区内，无法在侧栏预览', {
          action: { label: '用默认程序打开', onClick: () => openExternal(link) },
        });
      } else toast.error(getApiErrorMessage(error, '无法在侧栏打开'));
    }
  };

  return <div {...props} onClickCapture={event => {
    const link = transcriptLink(event);
    if (!link || link.type === 'mail' || event.button !== 0 || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
    if (!useConversationStore.getState().currentConversation) return;
    event.preventDefault();
    event.stopPropagation();
    void preview(link);
  }} onContextMenu={event => {
    const link = transcriptLink(event);
    if (!link) return;
    event.preventDefault();
    event.stopPropagation();
    setMenu({ link, x: event.clientX, y: event.clientY });
  }}>
    {children}
    {menu && createPortal(<FileContextMenu x={menu.x} y={menu.y} onClose={() => setMenu(null)} items={[
      { key: 'preview', label: '在侧栏打开', icon: <PanelRightOpen size={15} />, disabled: menu.link.type === 'mail' || !useConversationStore.getState().currentConversation,
        onSelect: () => void preview(menu.link) },
      { key: 'external', label: '用默认外部程序打开', icon: <ExternalLink size={15} />,
        onSelect: () => openExternal(menu.link) },
      { key: 'reveal', label: '在文件夹中显示', icon: <FolderOpen size={15} />, disabled: menu.link.type !== 'local',
        onSelect: () => void filesApi.reveal(menu.link.path).catch(error => toast.error(getApiErrorMessage(error, '定位失败'))) },
    ]} />, document.body)}
  </div>;
}
