import { useEffect, useState } from 'react';
import { FlaskConical } from 'lucide-react';
import { configApi } from '@/api/config';
import { Input } from '@/components/ui/input';
import { Switch } from '@/components/ui/switch';
import type { SupervisionConfig } from '@/types/model';
import { toast } from '@/utils/toast';

const WAKEUPS = [
  { key: 'turn_finished', title: '执行轮次结束', detail: '执行者每次回答结束后检查结果，不阻塞后续执行；不包含单次工具调用结束。' },
  { key: 'goal_stopped', title: '目标停止推进', detail: '目标完成、受阻、用量受限或暂停时复核；用户暂停和重启暂停仍需用户恢复。' },
  { key: 'timed_review', title: '定时复核', detail: '执行仍在进行时，程序按全局间隔检查耗时、实际进展和当前路线。' },
] as const;

export function ExperimentalSection() {
  const [config, setConfig] = useState<SupervisionConfig | null>(null);
  const [interval, setInterval] = useState('');
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState('');

  useEffect(() => {
    let mounted = true;
    void configApi.get().then(data => {
      if (!mounted) return;
      const current = data.experimental!.supervision;
      setConfig(current);
      setInterval(String(current.review_interval_seconds));
    }).catch(() => { if (mounted) setError('加载实验性设置失败，请重新打开此页。'); });
    return () => { mounted = false; };
  }, []);

  const save = async (next: SupervisionConfig) => {
    const previous = config;
    setConfig(next);
    setSaving(true);
    try {
      await configApi.update({ experimental: { supervision: next } });
    } catch {
      setConfig(previous);
      setInterval(String(previous!.review_interval_seconds));
      toast.error('保存实验性设置失败');
    } finally {
      setSaving(false);
    }
  };

  const saveInterval = () => {
    if (!config) return;
    const value = Number(interval);
    if (!Number.isSafeInteger(value) || value < 1) {
      setInterval(String(config.review_interval_seconds));
      toast.error('复核间隔必须是大于 0 的整数');
    } else if (value !== config.review_interval_seconds) {
      void save({ ...config, review_interval_seconds: value });
    }
  };

  return <div className="flex h-full min-h-0 flex-col">
    <header className="shrink-0 px-6 pb-4 pt-6">
      <h1 className="flex items-center gap-2 text-2xl font-semibold" style={{ color: 'var(--fg-85)' }}>
        <FlaskConical className="h-5 w-5" />实验性功能
      </h1>
      <p className="mt-2 text-sm" style={{ color: 'var(--fg-secondary)' }}>全局设置，自动保存并作用于正在运行的监督执行会话。</p>
    </header>
    <div className="custom-scrollbar min-h-0 flex-1 overflow-y-auto px-6 pb-6">
      <section className="max-w-[760px] rounded-xl p-4" style={{ border: '0.5px solid var(--border)' }}>
        <h2 className="text-base font-medium" style={{ color: 'var(--fg-85)' }}>监督者自动唤醒</h2>
        <p className="mt-1 text-sm" style={{ color: 'var(--fg-secondary)' }}>3 类事件可独立开关；轮次结束与目标停止重合时只唤醒 1 次。</p>
        {error ? <p role="alert" className="mt-4 text-sm" style={{ color: 'var(--destructive)' }}>{error}</p>
          : !config ? <p className="mt-4 text-sm" style={{ color: 'var(--fg-secondary)' }}>加载中…</p>
          : <>
            {WAKEUPS.map(({ key, title, detail }) => <label key={key} className="flex items-center justify-between gap-6 py-4">
              <span className="min-w-0">
                <span className="block text-sm font-medium" style={{ color: 'var(--fg-85)' }}>{title}</span>
                <span className="mt-1 block text-sm leading-5" style={{ color: 'var(--fg-secondary)' }}>{detail}</span>
              </span>
              <Switch aria-label={title} checked={config[key]} disabled={saving} onCheckedChange={enabled => void save({ ...config, [key]: enabled })} />
            </label>)}
            <label className="mt-2 flex items-center justify-between gap-6 border-t pt-4 text-sm" style={{ borderColor: 'var(--border)', color: 'var(--fg-secondary)' }}>
              <span>复核间隔<span className="mt-1 block">监督轮次结束后，程序自动按此间隔重新计时。</span></span>
              <span className="flex shrink-0 items-center gap-2">
                <Input className="w-24" aria-label="复核间隔" type="number" min={1} step={1} value={interval}
                  disabled={saving || !config.timed_review} onChange={event => setInterval(event.target.value)}
                  onBlur={saveInterval} onKeyDown={event => { if (event.key === 'Enter') event.currentTarget.blur(); }} />s
              </span>
            </label>
          </>}
      </section>
    </div>
  </div>;
}
