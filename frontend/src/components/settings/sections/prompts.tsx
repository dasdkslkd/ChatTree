import { useEffect, useState } from 'react';
import { cn } from '@/lib/utils';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { Label } from '@/components/ui/label';
import { Textarea } from '@/components/ui/textarea';
import { TextTooltip } from '@/components/ui/text-tooltip';
import { InlineConfirmInput, InlineConfirmTextarea } from '@/components/ui/inline-confirm-input';
import { Plus, Trash2, Loader2, Save, Pencil } from 'lucide-react';
import { toast } from '@/utils/toast';
import { promptApi } from '@/api/prompt';
import { usePromptStore } from '@/store/promptStore';
import type { Prompt, PromptResponse } from '@/types/prompt';

export function PromptsSection() {
  const { prompts, currentPrompt, loading, loadPrompts, loadPrompt, savePrompt, deletePrompt, clearCurrentPrompt } = usePromptStore();

  const [editingPrompt, setEditingPrompt] = useState<Prompt | null>(null);
  const [isNew, setIsNew] = useState(false);
  const [saving, setSaving] = useState(false);
  const [deletedPrompt, setDeletedPrompt] = useState<Prompt | null>(null);

  useEffect(() => { loadPrompts(); }, [loadPrompts]);

  const handleSelectPrompt = async (prompt: PromptResponse) => {
    setIsNew(false);
    await loadPrompt(prompt.id);
  };

  useEffect(() => {
    if (currentPrompt && !isNew) {
      setEditingPrompt({ ...currentPrompt });
    }
  }, [currentPrompt, isNew]);

  const handleCreateNew = () => {
    clearCurrentPrompt();
    setEditingPrompt({ id: `prompt_${Date.now()}`, title: '新提示词', content: '' });
    setIsNew(true);
  };

  const handleSave = async () => {
    if (!editingPrompt || !editingPrompt.title.trim()) return;
    try {
      setSaving(true);
      await savePrompt(editingPrompt);
      await loadPrompt(editingPrompt.id);
      toast.success('保存成功');
      setIsNew(false);
    } catch {
      toast.error('保存提示词失败');
    } finally {
      setSaving(false);
    }
  };

  const persistPrompt = async (next: Prompt) => {
    if (saving) return;
    setSaving(true);
    const previous = editingPrompt;
    setEditingPrompt(next);
    try {
      await savePrompt(next);
    } catch {
      setEditingPrompt(previous);
      toast.error('保存提示词失败');
    } finally {
      setSaving(false);
    }
  };

  const handleDeletePrompt = async (prompt: PromptResponse) => {
    try {
      const fullPrompt = editingPrompt?.id === prompt.id
        ? editingPrompt
        : currentPrompt?.id === prompt.id ? currentPrompt : await promptApi.load(prompt.id);
      await deletePrompt(prompt.id);
      setDeletedPrompt(fullPrompt);
      if (editingPrompt?.id === prompt.id) {
        setEditingPrompt(null);
        setIsNew(false);
      }
    } catch {
      toast.error('删除提示词失败');
    }
  };

  const handleUndoDeletePrompt = async () => {
    if (!deletedPrompt) return;
    try {
      await promptApi.save(deletedPrompt);
      setDeletedPrompt(null);
      await loadPrompts();
    } catch {
      toast.error('恢复提示词失败');
    }
  };

  const handleCancel = () => {
    if (currentPrompt) setEditingPrompt({ ...currentPrompt });
    else setEditingPrompt(null);
    setIsNew(false);
  };

  return (
    <div className="flex h-full">
      {/* Left: prompt list */}
      <div
        className="flex flex-col flex-shrink-0 overflow-hidden"
        style={{ width: '180px', borderRight: '0.5px solid var(--border)' }}
      >
        <div
          className="flex items-center justify-between px-3 py-2.5 flex-shrink-0"
          style={{ borderBottom: '0.5px solid var(--border)' }}
        >
          <span className="text-sm font-medium" style={{ color: 'var(--fg-85)' }}>提示词</span>
          <TextTooltip content="新建提示词">
            <button
              className="hover-row w-6 h-6 flex items-center justify-center rounded cursor-pointer bg-transparent border-none"
              style={{ color: 'var(--icon-tertiary)' }}
              onClick={handleCreateNew}
              aria-label="新建提示词"
            >
              <Plus className="h-4 w-4" />
            </button>
          </TextTooltip>
        </div>
        {deletedPrompt && (
          <div
            className="mx-2 mt-2 flex flex-shrink-0 items-center justify-between gap-2 rounded-lg px-2 py-1.5 text-xs"
            style={{ background: 'var(--accent-soft)' }}
            role="status"
          >
            <span className="min-w-0 truncate" style={{ color: 'var(--fg-85)' }}>
              已删除「{deletedPrompt.title}」
            </span>
            <button
              className="hover-row flex-shrink-0 rounded px-1.5 py-0.5 cursor-pointer bg-transparent border-none"
              style={{ color: 'var(--icon-accent)' }}
              onClick={() => void handleUndoDeletePrompt()}
            >
              撤销
            </button>
          </div>
        )}
        <div className="flex-1 overflow-y-auto p-1.5 custom-scrollbar">
          {loading && prompts.length === 0 ? (
            <div className="flex items-center justify-center py-8">
              <Loader2 className="h-4 w-4 animate-spin" style={{ color: 'var(--icon-accent)' }} />
            </div>
          ) : prompts.length === 0 ? (
            <div className="px-3 py-8 text-center text-xs" style={{ color: 'var(--fg-tertiary)' }}>
              暂无提示词
            </div>
          ) : (
            prompts.map((prompt) => (
              <div
                key={prompt.id}
                className={cn(
                  'hover-row flex items-center justify-between px-2.5 py-1.5 rounded-lg cursor-pointer group',
                  currentPrompt?.id === prompt.id && 'is-active',
                )}
                style={{ color: 'var(--fg-85)' }}
                onClick={() => handleSelectPrompt(prompt)}
              >
                <span className="flex-1 truncate text-sm">{prompt.title}</span>
                <TextTooltip content="删除提示词">
                  <button
                    className="w-5 h-5 flex items-center justify-center rounded cursor-pointer bg-transparent border-none text-[var(--icon-tertiary)] opacity-0 group-hover:opacity-100 focus:opacity-100 transition-opacity hover:bg-[var(--bg-button-tertiary-hover)] hover:text-[var(--accent-red)]"
                    onClick={(e) => {
                      e.stopPropagation();
                      void handleDeletePrompt(prompt);
                    }}
                    aria-label={`删除提示词 ${prompt.title}`}
                  >
                    <Trash2 className="h-3 w-3" />
                  </button>
                </TextTooltip>
              </div>
            ))
          )}
        </div>
      </div>

      {/* Right: editor */}
      <div className="flex-1 flex flex-col min-h-0 overflow-hidden">
        {/* Fixed header */}
        <div className="flex-shrink-0 px-6 pt-6 pb-4">
          <h1 className="text-2xl font-semibold mb-1" style={{ color: 'var(--fg-85)' }}>
            {editingPrompt ? (isNew ? '新建提示词' : '编辑提示词') : '提示词'}
          </h1>
          <p className="text-sm" style={{ color: 'var(--fg-secondary)' }}>
            {editingPrompt ? '配置系统提示词' : '管理系统提示词'}
          </p>
        </div>

        {/* Scrollable content */}
        <div className="flex-1 overflow-y-auto custom-scrollbar min-h-0 px-6 pb-6">
          {editingPrompt ? (
            <div key={editingPrompt.id} className="space-y-4 max-w-[500px]">
              <div className="space-y-2">
                <Label>标题</Label>
                {isNew ? (
                  <Input
                    value={editingPrompt.title}
                    onChange={(e) => setEditingPrompt({ ...editingPrompt, title: e.target.value })}
                    placeholder="输入提示词标题"
                  />
                ) : (
                  <InlineConfirmInput
                    value={editingPrompt.title}
                    onConfirm={(value) => {
                      const title = value.trim();
                      if (!title) { toast.error('标题不能为空'); return; }
                      void persistPrompt({ ...editingPrompt, title });
                    }}
                    placeholder="输入提示词标题"
                    disabled={saving}
                  />
                )}
              </div>
              <div className="space-y-2">
                <Label>内容</Label>
                {isNew ? (
                  <Textarea
                    value={editingPrompt.content}
                    onChange={(e) => setEditingPrompt({ ...editingPrompt, content: e.target.value })}
                    placeholder="输入系统提示词内容..."
                    className="min-h-[250px] resize-y text-sm leading-relaxed"
                  />
                ) : (
                  <InlineConfirmTextarea
                    value={editingPrompt.content}
                    onConfirm={(content) => void persistPrompt({ ...editingPrompt, content })}
                    placeholder="输入系统提示词内容..."
                    className="min-h-[250px] resize-y text-sm leading-relaxed"
                    disabled={saving}
                  />
                )}
              </div>
              <p className="text-xs" style={{ color: 'var(--fg-tertiary)' }}>
                系统提示词将作为对话的上下文，指导 AI 的行为和回复风格。
              </p>
              {isNew ? (
                <div className="flex gap-2 justify-end pt-2">
                  <Button variant="outline" onClick={handleCancel}>取消</Button>
                  <Button onClick={handleSave} disabled={saving || !editingPrompt.title.trim()}>
                    {saving ? <Loader2 className="h-4 w-4 mr-1 animate-spin" /> : <Save className="h-4 w-4 mr-1" />}
                    {saving ? '保存中...' : '创建'}
                  </Button>
                </div>
              ) : (
                <p className="text-xs" style={{ color: 'var(--fg-tertiary)' }}>
                  {saving ? '保存中...' : '修改后点击输入框右下角的确认按钮保存。'}
                </p>
              )}
            </div>
          ) : (
            <div className="flex flex-col items-center justify-center h-full" style={{ color: 'var(--fg-tertiary)' }}>
              <Pencil className="h-10 w-10 mb-3" />
              <p className="text-sm">选择一个提示词进行编辑</p>
              <p className="text-xs mt-1">或点击 + 创建新的</p>
            </div>
          )}
        </div>

        {/* Footer spacer */}
        <div className="flex-shrink-0 h-2" />
      </div>
    </div>
  );
}
