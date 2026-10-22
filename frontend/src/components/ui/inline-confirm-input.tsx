import { useEffect, useRef, useState } from 'react';
import { Check, Loader2 } from 'lucide-react';

import { Input } from '@/components/ui/input';
import { Textarea } from '@/components/ui/textarea';
import { cn } from '@/lib/utils';

type ConfirmHandler = (value: string) => void | Promise<unknown>;

function useInlineConfirm(value: string, onConfirm: ConfirmHandler, disabled?: boolean) {
  const [draft, setDraft] = useState(value);
  const [saving, setSaving] = useState(false);
  const dirty = draft !== value;
  const dirtyRef = useRef(dirty);
  dirtyRef.current = dirty;

  useEffect(() => {
    if (!dirtyRef.current) setDraft(value);
  }, [value]);

  const confirm = async () => {
    if (!dirty || disabled || saving) return;
    setSaving(true);
    try {
      await onConfirm(draft);
    } finally {
      setSaving(false);
    }
  };

  return { draft, setDraft, dirty, saving, confirm };
}

function ConfirmButton({
  visible,
  saving,
  disabled,
  onClick,
  className,
}: {
  visible: boolean;
  saving: boolean;
  disabled?: boolean;
  onClick: () => void;
  className: string;
}) {
  if (!visible) return null;
  return (
    <button
      type="button"
      className={cn(
        'hover-row absolute z-10 flex h-6 w-6 items-center justify-center rounded-md border-none cursor-pointer disabled:cursor-not-allowed disabled:opacity-50',
        className,
      )}
      style={{
        background: 'var(--bg-elevated)',
        border: '0.5px solid var(--border)',
        color: 'var(--icon-accent)',
      }}
      onClick={onClick}
      disabled={disabled || saving}
      aria-label="确认修改"
    >
      {saving ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Check className="h-3.5 w-3.5" />}
    </button>
  );
}

export function InlineConfirmInput({
  value,
  onConfirm,
  disabled,
  className,
  wrapperClassName,
  onKeyDown,
  ...props
}: Omit<React.InputHTMLAttributes<HTMLInputElement>, 'value' | 'onChange'> & {
  value: string;
  onConfirm: ConfirmHandler;
  wrapperClassName?: string;
}) {
  const { draft, setDraft, dirty, saving, confirm } = useInlineConfirm(value, onConfirm, disabled);
  return (
    <div className={cn('relative', wrapperClassName)}>
      <Input
        {...props}
        value={draft}
        disabled={disabled}
        onChange={(event) => setDraft(event.target.value)}
        onKeyDown={(event) => {
          onKeyDown?.(event);
          if (event.defaultPrevented) return;
          if (event.key === 'Enter') {
            event.preventDefault();
            void confirm();
          } else if (event.key === 'Escape') {
            setDraft(value);
          }
        }}
        className={cn(dirty && 'pr-9', className)}
      />
      <ConfirmButton
        visible={dirty}
        saving={saving}
        disabled={disabled}
        onClick={() => void confirm()}
        className="right-1.5 top-1/2 -translate-y-1/2"
      />
    </div>
  );
}

export function InlineConfirmTextarea({
  value,
  onConfirm,
  disabled,
  className,
  wrapperClassName,
  onKeyDown,
  ...props
}: Omit<React.TextareaHTMLAttributes<HTMLTextAreaElement>, 'value' | 'onChange'> & {
  value: string;
  onConfirm: ConfirmHandler;
  wrapperClassName?: string;
}) {
  const { draft, setDraft, dirty, saving, confirm } = useInlineConfirm(value, onConfirm, disabled);
  return (
    <div className={cn('relative', wrapperClassName)}>
      <Textarea
        {...props}
        value={draft}
        disabled={disabled}
        onChange={(event) => setDraft(event.target.value)}
        onKeyDown={(event) => {
          onKeyDown?.(event);
          if (event.defaultPrevented) return;
          if (event.key === 'Escape') {
            setDraft(value);
          } else if (event.key === 'Enter' && (event.ctrlKey || event.metaKey)) {
            event.preventDefault();
            void confirm();
          }
        }}
        className={cn(dirty && 'pb-9', className)}
      />
      <ConfirmButton
        visible={dirty}
        saving={saving}
        disabled={disabled}
        onClick={() => void confirm()}
        className="bottom-1.5 right-1.5"
      />
    </div>
  );
}
