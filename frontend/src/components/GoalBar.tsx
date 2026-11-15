import { useEffect, useState } from 'react';
import { Flag, Pause, Play, Pencil, X } from 'lucide-react';
import { Button } from './ui/button';
import { Input } from './ui/input';
import { Textarea } from './ui/textarea';
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from './ui/dialog';
import { TextTooltip } from './ui/text-tooltip';
import type { ConversationGoal } from '../api/execution';

const labels = {
  active: '正在追求目标', paused: '目标已暂停', blocked: '目标受阻',
  usage_limited: '用量受限', budget_limited: '预算已耗尽', complete: '目标已完成',
};

interface Props {
  goal: ConversationGoal | null;
  open: boolean;
  onOpenChange: (open: boolean) => void;
  onSave: (objective: string, budget: number | null) => Promise<void>;
  onStatus: (status: 'active' | 'paused') => Promise<void>;
  onClear: () => Promise<void>;
  supervised?: boolean;
}

export function GoalBar({ goal, open, onOpenChange, onSave, onStatus, onClear, supervised = false }: Props) {
  const [objective, setObjective] = useState('');
  const [budget, setBudget] = useState('');
  const [pending, setPending] = useState(false);
  const [error, setError] = useState('');
  const [now, setNow] = useState(Date.now());
  useEffect(() => {
    if (goal?.status !== 'active') return;
    const timer = window.setInterval(() => setNow(Date.now()), 1000);
    return () => window.clearInterval(timer);
  }, [goal?.status]);
  const action = async (operation: () => Promise<void>) => {
    setPending(true);
    setError('');
    try { await operation(); }
    catch (cause) { setError(cause instanceof Error ? cause.message : '目标操作失败'); }
    finally { setPending(false); }
  };
  const edit = () => {
    setObjective(goal?.objective ?? '');
    setBudget(goal?.token_budget?.toString() ?? '');
    setError('');
    onOpenChange(true);
  };
  const elapsed = Math.floor(Math.max(0, (goal?.time_used_seconds ?? 0)
    + (goal?.active_since != null ? now / 1000 - goal.active_since : 0)));
  const usageLabel = goal ? goal.token_budget !== null
    ? `${goal.tokens_used.toLocaleString()} / ${goal.token_budget.toLocaleString()}`
    : `${Math.floor(elapsed / 60)} 分 ${elapsed % 60} 秒` : '';
  const statusLabel = goal && supervised && goal.status === 'complete'
    ? goal.supervision_accepted ? '监督验收完成' : '待监督验收'
    : goal ? labels[goal.status] : '';
  return <>
    {goal && <div className="flex min-w-0 items-center gap-1 whitespace-nowrap px-3 py-1 text-xs" style={{ color: 'var(--fg-secondary)' }}>
        <Flag className="h-3.5 w-3.5 shrink-0" style={{ color: 'var(--icon-accent)' }} />
        <TextTooltip content={[goal.objective, error || goal.reason].filter(Boolean).join('\n')} className="whitespace-pre-wrap">
          <button className="flex min-w-0 flex-1 items-center gap-2 overflow-hidden text-left" onClick={supervised ? undefined : edit}>
          <span className="shrink-0" style={error ? { color: 'var(--destructive)' } : undefined}>{error ? '目标操作失败' : statusLabel}</span>
          <span className="truncate" style={{ color: 'var(--fg-tertiary)' }}>{goal.objective}</span>
        </button></TextTooltip>
        <TextTooltip content={usageLabel}><span className="min-w-0 max-w-[35%] truncate tabular-nums" style={{ color: 'var(--fg-tertiary)' }}>{usageLabel}</span></TextTooltip>
        {goal.status !== 'complete' && <TextTooltip content={goal.status === 'active' ? '暂停目标' : '恢复目标'}>
          <Button size="icon-sm" variant="ghost" disabled={pending} aria-label={goal.status === 'active' ? '暂停目标' : '恢复目标'}
            onClick={() => void action(() => onStatus(goal.status === 'active' ? 'paused' : 'active'))}>
            {goal.status === 'active' ? <Pause className="h-3.5 w-3.5" /> : <Play className="h-3.5 w-3.5" />}
          </Button>
        </TextTooltip>}
        {!supervised && <><TextTooltip content="编辑目标"><Button size="icon-sm" variant="ghost" disabled={pending} onClick={edit} aria-label="编辑目标"><Pencil className="h-3.5 w-3.5" /></Button></TextTooltip>
        <TextTooltip content="清除目标"><Button size="icon-sm" variant="ghost" disabled={pending} onClick={() => void action(onClear)} aria-label="清除目标"><X className="h-3.5 w-3.5" /></Button></TextTooltip></>}
    </div>}
    <Dialog open={open} onOpenChange={(value) => { if (!pending) onOpenChange(value); }}>
      <DialogContent onOpenAutoFocus={() => { setObjective(goal?.objective ?? ''); setBudget(goal?.token_budget?.toString() ?? ''); setError(''); }}>
        <DialogHeader><DialogTitle>{goal ? '编辑目标' : '设置目标'}</DialogTitle>
          <DialogDescription>说明要达到的结果和验收条件。目标会在多轮之间持续推进。</DialogDescription>
        </DialogHeader>
        <Textarea aria-label="目标内容" placeholder="希望达到什么结果，怎样验证已经完成？" rows={7} value={objective} onChange={(event) => setObjective(event.target.value)} disabled={pending} />
        <label className="grid gap-2 text-sm">词元预算（留空表示不限）
          <Input aria-label="词元预算" type="number" min={1} step={1} value={budget} onChange={(event) => setBudget(event.target.value)} disabled={pending} />
        </label>
        {error && <p className="text-sm" role="alert" style={{ color: 'var(--destructive)' }}>{error}</p>}
        <DialogFooter><Button variant="outline" disabled={pending} onClick={() => onOpenChange(false)}>取消</Button>
          <Button disabled={pending || !objective.trim() || (budget !== '' && (!Number.isSafeInteger(Number(budget)) || Number(budget) <= 0))}
            onClick={() => void action(async () => { await onSave(objective.trim(), budget === '' ? null : Number(budget)); onOpenChange(false); })}>
            {pending ? '保存中…' : '保存目标'}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  </>;
}
