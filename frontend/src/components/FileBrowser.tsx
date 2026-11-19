import { Fragment, memo, useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  ChevronRight,
  Copy,
  ExternalLink,
  File,
  Folder,
  FolderOpen,
  FolderTree,
  Pencil,
  Trash2,
  X,
} from 'lucide-react';
import { toast } from '@/utils/toast';
import { filesApi, type FileEntry } from '../api/files';
import { getApiErrorMessage } from '../api/errors';
import { useFileRefresh } from '../hooks/useFileRefresh';
import { FileViewer } from './FileViewer';
import { Button } from './ui/button';
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from './ui/dialog';
import { Input } from './ui/input';
import { TextTooltip } from './ui/text-tooltip';
import { FileContextMenu, type ContextMenuItem } from './FileContextMenu';

import type { SidebarTarget } from './ConversationLinks';

type PreviewTab = SidebarTarget & { name: string };

interface TreeNode {
  name: string;
  path: string;
  type: 'dir' | 'file';
  size: number;
  expanded: boolean;
  loading: boolean;
  children: TreeNode[];
}

interface MenuTarget {
  x: number;
  y: number;
  kind: 'file' | 'dir' | 'tab';
  path: string;
  name: string;
}

function joinPath(parent: string, name: string): string {
  return `${parent.replace(/[\\/]+$/, '')}/${name}`;
}

/** 取目录/文件路径的显示名（末段）。 */
function baseName(path: string): string {
  const cleaned = path.replace(/[\\/]+$/, '');
  const parts = cleaned.split(/[\\/]/).filter(Boolean);
  return parts[parts.length - 1] || cleaned;
}

/** 判断路径是否落在某个根目录之下。 */
function isUnderAnyRoot(path: string, roots: string[]): boolean {
  const p = path.replace(/\\/g, '/');
  return roots.some((root) => p.startsWith(`${root.replace(/\\/g, '/')}/`));
}

function toNode(entry: FileEntry, parentPath: string): TreeNode {
  return {
    name: entry.name,
    path: joinPath(parentPath, entry.name),
    type: entry.type,
    size: entry.size,
    expanded: false,
    loading: false,
    children: [],
  };
}

/** 目录重新读取后保留同一路径的展开状态；未变化的节点沿用原引用。 */
function mergeEntries(node: TreeNode, entries: FileEntry[]): TreeNode {
  const existing = new Map(node.children.map((child) => [child.name, child]));
  const children = entries.map((entry) => {
    const child = existing.get(entry.name);
    if (!child || child.type !== entry.type) return toNode(entry, node.path);
    return child.size === entry.size ? child : { ...child, size: entry.size };
  });
  return children.length === node.children.length && children.every((child, index) => child === node.children[index])
    ? node
    : { ...node, children };
}

/** 按路径在树中查找节点（含子目录，递归）。 */
function findNode(nodes: TreeNode[], path: string): TreeNode | null {
  for (const node of nodes) {
    if (node.path === path) return node;
    if (node.type === 'dir' && node.children.length) {
      const found = findNode(node.children, path);
      if (found) return found;
    }
  }
  return null;
}

/** 按路径重建树，仅替换目标节点为新对象，其余引用保持不变。 */
function updateNodeInTree(nodes: TreeNode[], path: string, updater: (node: TreeNode) => TreeNode): TreeNode[] {
  const updated = nodes.map((node) => {
    if (node.path === path) return updater(node);
    if (node.type === 'dir' && node.children.length) {
      const newer = updateNodeInTree(node.children, path, updater);
      if (newer !== node.children) return { ...node, children: newer };
    }
    return node;
  });
  return updated.every((node, index) => node === nodes[index]) ? nodes : updated;
}

/** 只保留实际浏览过的对话；隐藏而不卸载，阅读位置与文件内容留在内存中。 */
export function ConversationFileBrowser({ conversationId, conversations, roots, visible, request }: {
  request?: (SidebarTarget & { conversationId: string }) | null;
  conversationId?: string; conversations: readonly { id: string }[]; roots: string[]; visible: boolean;
}) {
  const [sessions, setSessions] = useState<Record<string, string[]>>({});
  useEffect(() => {
    setSessions((current) => {
      const ids = new Set(conversations.map((conversation) => conversation.id));
      const next = Object.fromEntries(Object.entries(current).filter(([id]) => ids.has(id) || id === conversationId));
      if (conversationId && visible) {
        next[conversationId] = roots;
      }
      return Object.keys(next).length === Object.keys(current).length
        && Object.entries(next).every(([id, paths]) => paths === current[id]) ? current : next;
    });
  }, [conversationId, conversations, roots, visible]);

  return <>
    {Object.entries(sessions).map(([id, paths]) => {
      const active = visible && id === conversationId;
      return <div key={id} className="min-h-0 flex-1 flex-col" style={{ display: active ? 'flex' : 'none' }}>
        <FileBrowser roots={paths} visible={active} request={request?.conversationId === id ? request : undefined} />
      </div>;
    })}
    {!conversationId && roots.length > 0 && <FileBrowser key={JSON.stringify(roots)} roots={roots} visible={visible} />}
    {!conversationId && roots.length === 0 && <Empty text="暂无可浏览的项目目录。" />}
  </>;
}

export function FileBrowser({ roots: rawRoots, visible = true, request }: {
  roots: string[]; visible?: boolean; request?: SidebarTarget;
}) {
  const [openFiles, setOpenFiles] = useState<PreviewTab[]>([]);
  const [activePath, setActivePath] = useState<string | null>(null);
  const activeTab = openFiles.find(file => file.path === activePath);
  const folder = activeTab?.type === 'dir' ? activeTab.path : null;
  const roots = useMemo(() => folder ? [folder] : [...new Set(rawRoots.filter(Boolean).map(root =>
    /^(?:[a-z]:[\\/]|\\\\)/i.test(root) ? root.replace(/\\/g, '/') : root))], [rawRoots, folder]);
  const [nodes, setNodes] = useState<TreeNode[] | null>(null);
  const nodesRef = useRef<TreeNode[] | null>(null);
  nodesRef.current = nodes;
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [selectedPath, setSelectedPath] = useState<string | null>(null);
  const [treeOpen, setTreeOpen] = useState(true);
  const [treeWidth, setTreeWidth] = useState(260);
  const [menu, setMenu] = useState<MenuTarget | null>(null);
  const [renameNode, setRenameNode] = useState<string | null>(null);
  const [renameValue, setRenameValue] = useState('');
  const [deleteTarget, setDeleteTarget] = useState<{ path: string; name: string } | null>(null);
  const [busy, setBusy] = useState(false);
  const tabBarRef = useRef<HTMLDivElement | null>(null);
  const treeDragRef = useRef<{ startX: number; startWidth: number } | null>(null);

  useEffect(() => {
    if (visible) return;
    setMenu(null);
    setRenameNode(null);
    setDeleteTarget(null);
    treeDragRef.current = null;
  }, [visible]);

  const loadTree = useCallback(async (signal: AbortSignal) => {
    const existing = nodesRef.current ?? [];
    const paths: string[] = [];
    const collect = (node: TreeNode) => {
      if (node.type !== 'dir' || !node.expanded || node.loading) return;
      paths.push(node.path);
      node.children.forEach(collect);
    };
    roots.forEach((root) => {
      const node = existing.find((item) => item.path === root);
      if (node) collect(node);
      else paths.push(root);
    });
    const results = await Promise.allSettled(paths.map((path) => filesApi.list(path, signal)));
    if (signal.aborted) return;
    setNodes((current) => {
      const previous = current ?? [];
      let next = roots.map((root) => previous.find((node) => node.path === root) ?? {
        name: baseName(root),
        path: root,
        type: 'dir' as const,
        size: 0,
        expanded: true,
        loading: false,
        children: [],
      });
      results.forEach((result, index) => {
        if (result.status === 'fulfilled') {
          next = updateNodeInTree(next, paths[index], (node) => mergeEntries(node, result.value.entries));
        }
      });
      return next.length === previous.length && next.every((node, index) => node === previous[index]) ? previous : next;
    });
    const failure = results.find((result, index) => result.status === 'rejected' && roots.includes(paths[index]));
    setError(failure?.status === 'rejected' ? getApiErrorMessage(failure.reason, '加载目录失败') : null);
    setLoading(false);
  }, [roots]);
  const reloadTop = useFileRefresh(loadTree, visible && (treeOpen || !!folder));

  const openTab = useCallback((target: SidebarTarget) => {
    setOpenFiles(files => files.some(file => file.path === target.path) ? files
      : [...files, { ...target, name: target.type === 'web' ? new URL(target.path).host : baseName(target.path) }]);
    setActivePath(target.path);
    setSelectedPath(target.type === 'web' ? null : target.path);
  }, []);

  useEffect(() => {
    if (!request) return;
    openTab(request);
    // 从对话打开时把侧栏宽度留给正文；文件树仍可手动展开。
    if (request.type !== 'dir') setTreeOpen(false);
  }, [request, openTab]);

  const selectNode = useCallback((node: TreeNode) => {
    if (node.type === 'file') openTab({ type: 'file', path: node.path });
    else setSelectedPath(node.path);
  }, [openTab]);

  const closeFile = useCallback((path: string) => {
    const next = openFiles.filter((f) => f.path !== path);
    setOpenFiles(next);
    setSelectedPath((sel) => (sel === path ? null : sel));
    if (activePath === path) {
      if (next.length === 0) {
        setActivePath(null);
      } else {
        const idx = openFiles.findIndex((f) => f.path === path);
        setActivePath(next[Math.min(idx, next.length - 1)].path);
      }
    }
  }, [activePath, openFiles]);

  const toggleDir = useCallback((dirPath: string) => {
    const dir = nodes ? findNode(nodes, dirPath) : null;
    if (!dir) return;
    if (dir.expanded) {
      setNodes((curr) => (curr ? updateNodeInTree(curr, dirPath, (node) => ({ ...node, expanded: false })) : curr));
      return;
    }
    setNodes((curr) => (curr ? updateNodeInTree(curr, dirPath, (node) => ({ ...node, loading: true })) : curr));
    filesApi
      .list(dirPath)
      .then((data) => {
        setNodes((curr) => (curr ? updateNodeInTree(curr, dirPath, (node) => ({ ...mergeEntries(node, data.entries), loading: false, expanded: true })) : curr));
      })
      .catch(() => {
        setNodes((curr) => (curr ? updateNodeInTree(curr, dirPath, (node) => ({ ...node, loading: false, expanded: false })) : curr));
      });
  }, [nodes]);

  useEffect(() => {
    const el = tabBarRef.current;
    if (!el) return;
    const onWheel = (event: WheelEvent) => {
      event.preventDefault();
      el.scrollLeft += event.deltaY || event.deltaX;
    };
    el.addEventListener('wheel', onWheel, { passive: false });
    return () => el.removeEventListener('wheel', onWheel);
  }, []);

  const beginTreeDrag = useCallback((event: React.PointerEvent) => {
    event.preventDefault();
    treeDragRef.current = { startX: event.clientX, startWidth: treeWidth };
    const handle = event.currentTarget as HTMLElement;
    handle.setPointerCapture(event.pointerId);
  }, [treeWidth]);

  const moveTreeDrag = useCallback((event: React.PointerEvent) => {
    const drag = treeDragRef.current;
    if (!drag) return;
    const width = drag.startWidth - (event.clientX - drag.startX);
    setTreeWidth(Math.min(480, Math.max(180, Math.round(width))));
  }, []);

  const endTreeDrag = useCallback(() => {
    treeDragRef.current = null;
  }, []);

  // ── 右键菜单 ─────────────────────────────────────────────────────────
  const openRowMenu = useCallback((node: TreeNode, event: React.MouseEvent) => {
    event.preventDefault();
    setMenu({ x: event.clientX, y: event.clientY, kind: node.type, path: node.path, name: node.name });
  }, []);

  const openTabMenu = useCallback((file: PreviewTab, event: React.MouseEvent) => {
    event.preventDefault();
    setMenu({ x: event.clientX, y: event.clientY, kind: 'tab', path: file.path, name: file.name });
  }, []);

  const renameRef = useRef({ path: '', original: '', value: '' });

  const openRename = useCallback((target: MenuTarget) => {
    renameRef.current = { path: target.path, original: target.name, value: target.name };
    setRenameNode(target.path);
    setRenameValue(target.name);
  }, []);

  const openDelete = useCallback((target: MenuTarget) => {
    setDeleteTarget({ path: target.path, name: target.name });
  }, []);

  const copyText = useCallback(async (text: string) => {
    try {
      await navigator.clipboard.writeText(text);
    } catch {
      toast.error('复制失败');
    }
  }, []);

  const relativePath = (path: string) => {
    const p = path.replace(/\\/g, '/');
    for (const root of roots) {
      const base = root.replace(/\\/g, '/');
      if (p.startsWith(`${base}/`)) return p.slice(base.length + 1);
    }
    return p;
  };

  const confirmRename = useCallback(async () => {
    if (!visible) return;
    const { path, original, value } = renameRef.current;
    const newName = value.trim();
    setRenameNode(null);
    if (!newName || newName === original) return;
    setBusy(true);
    try {
      const res = await filesApi.rename(path, newName);
      setOpenFiles((files) => files.map((f) => (f.path === path ? { ...f, path: res.path, name: newName } : f)));
      setActivePath((p) => (p === path ? res.path : p));
      setSelectedPath((p) => (p === path ? res.path : p));
      reloadTop();
    } catch (loadError) {
      toast.error(getApiErrorMessage(loadError, '重命名失败'));
    } finally {
      setBusy(false);
    }
  }, [reloadTop, visible]);

  const cancelRename = useCallback(() => setRenameNode(null), []);

  const confirmDelete = async () => {
    if (!deleteTarget) return;
    setBusy(true);
    try {
      const target = deleteTarget.path;
      const isRemoved = (p: string) => p === target || p.startsWith(`${target}/`);
      await filesApi.delete(target);
      setOpenFiles((files) => files.filter((f) => !isRemoved(f.path)));
      setActivePath((p) => (p && isRemoved(p) ? null : p));
      setSelectedPath((p) => (p && isRemoved(p) ? null : p));
      reloadTop();
    } catch (loadError) {
      toast.error(getApiErrorMessage(loadError, '删除失败'));
    } finally {
      setBusy(false);
      setDeleteTarget(null);
    }
  };

  const menuItems: ContextMenuItem[] = menu?.kind === 'tab' && openFiles.some(file => file.path === menu.path && file.type === 'web')
    ? [{ key: 'external', label: '用默认外部程序打开', icon: <ExternalLink size={15} />,
         onSelect: () => { window.open(menu.path, '_blank', 'noopener,noreferrer'); } },
       { key: 'copy', label: '复制网址', icon: <Copy size={15} />, onSelect: () => void copyText(menu.path) }]
    : menu ? [
        {
          key: 'reveal',
          label: '在文件资源管理器中显示',
          icon: <FolderOpen className="h-3.5 w-3.5" />,
          onSelect: () =>
            filesApi.reveal(menu.path).catch((loadError) => toast.error(getApiErrorMessage(loadError, '定位失败'))),
        },
        {
          key: 'copy',
          label: '复制路径',
          icon: <Copy className="h-3.5 w-3.5" />,
          onSelect: () => copyText(menu.path.replace(/\\/g, '/')),
        },
        {
          key: 'copyRelative',
          label: '复制相对路径',
          icon: <Copy className="h-3.5 w-3.5" />,
          disabled: !isUnderAnyRoot(menu.path, roots),
          onSelect: () => copyText(relativePath(menu.path)),
        },
        ...(menu.kind !== 'tab'
          ? [{
              key: 'rename',
              label: '重命名',
              icon: <Pencil className="h-3.5 w-3.5" />,
              separatorBefore: true,
              onSelect: () => openRename(menu),
            }]
          : []),
        {
          key: 'delete',
          label: '删除',
          icon: <Trash2 className="h-3.5 w-3.5" />,
          destructive: true,
          onSelect: () => openDelete(menu),
        },
      ]
    : [];

  const treeBody = useMemo(() => {
    if (loading) return <Empty text="加载中..." />;
    if (error) return <Empty text={error} />;
    if (!nodes || nodes.length === 0) return <Empty text="空目录" />;
    return nodes.map((node) => (
      <TreeRow
        key={node.path}
        node={node}
        depth={0}
        selectedPath={selectedPath}
        onSelect={selectNode}
        onToggleDir={toggleDir}
        onContextMenu={openRowMenu}
        editingPath={renameNode}
        renameValue={renameValue}
        onRenameChange={setRenameValue}
        onRenameCommit={confirmRename}
        onRenameCancel={cancelRename}
      />
    ));
  }, [loading, error, nodes, selectedPath, selectNode, toggleDir, renameNode, renameValue, confirmRename, cancelRename]);

  return (
    <div className="flex min-h-0 w-full min-w-0 flex-1 flex-col">
      {/* 标签栏：文件操作与标签同排，给正文留出阅读空间。 */}
      <div className="flex h-8 shrink-0 items-center border-b" style={{ borderColor: 'var(--border)' }}>
        <div
          ref={tabBarRef}
          className="flex min-w-0 flex-1 items-center gap-1 overflow-x-auto px-1.5"
          style={{ scrollbarWidth: 'thin', scrollbarColor: 'var(--fg-tertiary) transparent' }}
        >
          <div className="flex min-w-0 flex-1 items-center gap-0.5">
            {openFiles.map((file) => {
              const active = file.path === activePath;
              return (
                <TextTooltip key={file.path} content={file.path}>
                  <button
                    type="button"
                    onClick={() => setActivePath(file.path)}
                    onContextMenu={(event) => openTabMenu(file, event)}
                    className="group flex max-w-44 shrink-0 items-center gap-1 rounded px-2 py-1 text-xs"
                    style={{
                      background: active ? 'var(--accent)' : 'transparent',
                      color: active ? 'var(--primary)' : 'var(--fg-85)',
                      boxShadow: active ? 'inset 0 -2px 0 var(--primary)' : undefined,
                    }}
                  >
                    <span className="truncate">{file.name}</span>
                    <TextTooltip content={`关闭 ${file.name}`}>
                      <span
                        role="button"
                        tabIndex={-1}
                        onClick={(event) => { event.stopPropagation(); closeFile(file.path); }}
                        aria-label={`关闭 ${file.name}`}
                        className="shrink-0 rounded opacity-0 hover:bg-[var(--bg-button-tertiary-hover)] group-hover:opacity-100"
                      >
                        <X className="h-3 w-3" style={{ color: 'var(--fg-tertiary)' }} />
                      </span>
                    </TextTooltip>
                  </button>
                </TextTooltip>
              );
            })}
            {openFiles.length === 0 && (
              <span className="truncate px-2 text-xs" style={{ color: 'var(--fg-tertiary)' }}>文件浏览</span>
            )}
          </div>
        </div>
        {activePath && activeTab?.type !== 'web' && <TextTooltip content="在系统应用中打开">
          <Button variant="ghost" size="icon-xs" className="mx-1" aria-label="在系统应用中打开"
            onClick={() => void filesApi.open(activePath).catch(error => toast.error(getApiErrorMessage(error, '打开文件失败')))}>
            <ExternalLink className="h-3.5 w-3.5" />
          </Button>
        </TextTooltip>}
        {!folder && <TextTooltip content="切换文件树">
          <Button
            variant={treeOpen ? 'secondary' : 'ghost'}
            size="icon-xs"
            className="mx-1 shrink-0"
            onClick={() => setTreeOpen((open) => !open)}
            aria-label="切换文件树"
          >
            <FolderTree className="h-4 w-4" />
          </Button>
        </TextTooltip>}
      </div>

      {/* 主体：左侧文件查看 + 右侧文件树，中间分割线可拖动 */}
      <div className="flex min-h-0 min-w-0 flex-1 overflow-hidden">
        {/* 左：文件查看器 */}
        <div className="flex min-h-0 min-w-0 flex-1 flex-col overflow-hidden">
          {openFiles.map((file) => (
            <div key={file.path} className="min-h-0 flex-1 flex-col" style={{ display: file.path === activePath ? 'flex' : 'none' }}>
              {file.type === 'web' ? <>
                <div className="flex items-center gap-2 border-b px-3 py-1.5 text-xs text-muted-foreground">
                  <span className="min-w-0 flex-1 truncate">{file.path}</span>
                  <a href={file.path} target="_blank" rel="noopener noreferrer" className="shrink-0 hover:underline">在浏览器中打开</a>
                </div>
                <iframe aria-label={`网页预览：${file.name}`} src={file.path} sandbox="allow-scripts allow-forms"
                  referrerPolicy="no-referrer" className="min-h-0 w-full flex-1 border-0 bg-white" />
              </> : file.type === 'dir'
                ? file.path === activePath && <div className="min-h-0 flex-1 overflow-auto py-1">{treeBody}</div>
                : <FileViewer path={file.path} name={file.name} visible={visible && file.path === activePath} />}
            </div>
          ))}
          {!activePath && <Empty text={roots.length ? "从文件树中选择文件以查看内容" : "暂无可浏览的项目目录。"} />}
        </div>

        {/* 分割线 */}
        {!folder && treeOpen && (
          <div
            role="separator"
            aria-orientation="vertical"
            tabIndex={0}
            className="shrink-0 cursor-col-resize border-l"
            style={{ borderColor: 'var(--border)', width: 3 }}
            onPointerDown={beginTreeDrag}
            onPointerMove={moveTreeDrag}
            onPointerUp={endTreeDrag}
            onPointerCancel={endTreeDrag}
          />
        )}

        {/* 右：文件树 */}
        {!folder && treeOpen && (
          <div className="flex shrink-0 flex-col" style={{ width: treeWidth }}>
            <div className="flex shrink-0 items-center gap-2 border-b px-3 py-2" style={{ borderColor: 'var(--border)' }}>
              <span className="min-w-0 flex-1 truncate text-xs" style={{ color: 'var(--fg-tertiary)' }}>
                {roots.length > 0 ? `${roots.length} 个工作区目录` : '文件树'}
              </span>
            </div>
            <div className="min-h-0 flex-1 overflow-y-auto overflow-x-hidden py-1 custom-scrollbar">
              {treeBody}
            </div>
          </div>
        )}
      </div>

      {visible && menu && (
        <FileContextMenu x={menu.x} y={menu.y} items={menuItems} onClose={() => setMenu(null)} />
      )}

      <Dialog
        open={visible && !!deleteTarget}
        onOpenChange={(open) => { if (!open) setDeleteTarget(null); }}
      >
        <DialogContent className="max-w-[420px]">
          <DialogHeader>
            <DialogTitle>删除确认</DialogTitle>
            <DialogDescription>
              确定删除「{deleteTarget?.name}」吗？此操作不可撤销。
            </DialogDescription>
          </DialogHeader>
          <DialogFooter>
            <Button variant="outline" onClick={() => setDeleteTarget(null)}>取消</Button>
            <Button variant="destructive" onClick={confirmDelete} disabled={busy}>删除</Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </div>
  );
}

const TreeRow = memo(function TreeRow({
  node,
  depth,
  selectedPath,
  onSelect,
  onToggleDir,
  onContextMenu,
  editingPath,
  renameValue,
  onRenameChange,
  onRenameCommit,
  onRenameCancel,
}: {
  node: TreeNode;
  depth: number;
  selectedPath: string | null;
  onSelect: (node: TreeNode) => void;
  onToggleDir: (path: string) => void;
  onContextMenu: (node: TreeNode, event: React.MouseEvent) => void;
  editingPath: string | null;
  renameValue: string;
  onRenameChange: (value: string) => void;
  onRenameCommit: () => void;
  onRenameCancel: () => void;
}) {
  const isDir = node.type === 'dir';
  const editing = node.path === editingPath;
  return (
    <Fragment>
      <div
        role="button"
        tabIndex={0}
        onClick={() => (isDir ? onToggleDir(node.path) : onSelect(node))}
        onKeyDown={(event) => {
          if (event.key === 'Enter') (isDir ? onToggleDir(node.path) : onSelect(node));
        }}
        onContextMenu={(event) => onContextMenu(node, event)}
        className="flex cursor-pointer select-none items-center gap-1 py-1 pr-2 text-sm hover:bg-[var(--bg-button-tertiary-hover)]"
        style={{
          paddingLeft: 8 + depth * 14,
          background: node.path === selectedPath ? 'var(--bg-button-tertiary-hover)' : undefined,
          color: 'var(--fg-85)',
        }}
      >
        <ChevronRight
          className={`h-3.5 w-3.5 shrink-0 transition-transform ${isDir && node.expanded ? 'rotate-90' : ''}`}
          style={{ color: 'var(--fg-tertiary)', visibility: isDir ? 'visible' : 'hidden' }}
        />
        {isDir ? (
          node.expanded
            ? <FolderOpen className="h-4 w-4 shrink-0" style={{ color: 'var(--fg-secondary)' }} />
            : <Folder className="h-4 w-4 shrink-0" style={{ color: 'var(--fg-secondary)' }} />
        ) : (
          <File className="h-4 w-4 shrink-0" style={{ color: 'var(--fg-secondary)' }} />
        )}
        {editing ? (
          <Input
            value={renameValue}
            onChange={(event) => onRenameChange(event.target.value)}
            onFocus={(event) => event.currentTarget.select()}
            onClick={(event) => event.stopPropagation()}
            onContextMenu={(event) => event.stopPropagation()}
            onKeyDown={(event) => {
              event.stopPropagation();
              if (event.key === 'Enter') onRenameCommit();
              else if (event.key === 'Escape') onRenameCancel();
            }}
            onBlur={onRenameCommit}
            autoFocus
            className="h-6 min-w-0 flex-1 px-1 py-0 text-sm"
          />
        ) : (
          <span className="min-w-0 truncate">{node.name}</span>
        )}
      </div>
      {isDir && node.expanded && (
        <div>
          {node.loading
            ? <Empty text="加载中..." />
            : node.children.map((child) => (
              <TreeRow
                key={child.path}
                node={child}
                depth={depth + 1}
                selectedPath={selectedPath}
                onSelect={onSelect}
                onToggleDir={onToggleDir}
                onContextMenu={onContextMenu}
                editingPath={editingPath}
                renameValue={renameValue}
                onRenameChange={onRenameChange}
                onRenameCommit={onRenameCommit}
                onRenameCancel={onRenameCancel}
              />
            ))}
        </div>
      )}
    </Fragment>
  );
});

function Empty({ text }: { text: string }) {
  return <div className="px-3 py-4 text-xs" style={{ color: 'var(--fg-tertiary)' }}>{text}</div>;
}
