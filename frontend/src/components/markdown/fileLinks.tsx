import { type AnchorHTMLAttributes, type MouseEvent, type ReactNode } from 'react';
import type { Components, ExtraProps } from 'react-markdown';
import { toast } from '@/utils/toast';
import { getApiErrorMessage } from '../../api/errors';
import { filesApi } from '../../api/files';
import { useConversationStore } from '../../store/conversationStore';
import { ABSOLUTE_FILE_PATH, FILE_LINK_PREFIX } from '../../utils/fileLinkDetection';

/* eslint-disable react-refresh/only-export-components */

export function FilePathLink({ path, children, ...rest }: {
  path: string;
  children?: ReactNode;
} & AnchorHTMLAttributes<HTMLAnchorElement>) {
  const handleClick = (event: MouseEvent<HTMLAnchorElement>) => {
    event.preventDefault();
    const workspace = useConversationStore.getState().currentConversation?.workspace;
    const root = workspace?.cwd || workspace?.workspace_roots?.[0];
    const absolute = !root || ABSOLUTE_FILE_PATH.test(path) || path.startsWith('//')
      ? path
      : `${root.replace(/[\\/]+$/, '')}/${path}`;
    filesApi.open(absolute).catch((error) => {
      toast.error(getApiErrorMessage(error, '打开文件失败'));
    });
  };
  return <a {...rest} href={`${FILE_LINK_PREFIX}${encodeURIComponent(path)}`} onClick={handleClick}>{children ?? path}</a>;
}

export const fileLinkComponents: Components = {
  a: FileOpenLink,
  p: ({ children, ...rest }) => {
    delete rest.node;
    return <p {...rest}>{typeof children === 'string' && children.length > 256
      ? children.match(/[\s\S]{1,256}/gu)!.map((chunk, index) => <span key={index}>{chunk}</span>)
      : children}</p>;
  },
};

export function FileOpenLink({ href, children, ...rest }: AnchorHTMLAttributes<HTMLAnchorElement> & ExtraProps) {
  delete rest.node;
  if (href?.startsWith(FILE_LINK_PREFIX)) {
    let path: string;
    try {
      path = decodeURIComponent(href.slice(FILE_LINK_PREFIX.length));
    } catch {
      return <>{children}</>;
    }
    return <FilePathLink {...rest} path={path}>{children}</FilePathLink>;
  }
  return <a {...rest} href={href} {...(/^(?:https?:)?\/\//i.test(href ?? '')
    ? { target: '_blank', rel: 'noopener noreferrer' } : {})}>{children}</a>;
}
