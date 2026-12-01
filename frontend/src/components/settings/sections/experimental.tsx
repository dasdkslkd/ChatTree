import { useEffect, useState } from 'react';
import { FlaskConical } from 'lucide-react';
import { configApi } from '@/api/config';
import { Input } from '@/components/ui/input';
import { Switch } from '@/components/ui/switch';
import type { ConfigData } from '@/types/model';
import { toast } from '@/utils/toast';

type Settings = NonNullable<ConfigData['experimental']>;

export function ExperimentalSection() {
  const [config, setConfig] = useState<Settings | null>(null);
  const [interval, setInterval] = useState('');
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState('');

  useEffect(() => {
    let mounted = true;
    void configApi.get().then(data => {
      if (!mounted) return;
      const current = data.experimental!;
      setConfig(current);
      setInterval(String(current.supervision.review_interval_seconds));
    }).catch(() => { if (mounted) setError('加载实验性设置失败，请重新打开此页。'); });
    return () => { mounted = false; };
  }, []);

  const save = async (change: Partial<Settings>) => {
    if (!config) return;
    setConfig({ ...config, ...change });
    setSaving(true);
    try {
      await configApi.update({ experimental: change });
    } catch {
      setConfig(config);
      setInterval(String(config.supervision.review_interval_seconds));
      toast.error('保存实验性设置失败');
    } finally {
      setSaving(false);
    }
  };

  const saveInterval = () => {
    if (!config) return;
    const value = Number(interval);
    if (!Number.isSafeInteger(value) || value < 1) {
      setInterval(String(config.supervision.review_interval_seconds));
      toast.error('复核间隔必须是大于 0 的整数');
    } else if (value !== config.supervision.review_interval_seconds) {
      void save({ supervision: { ...config.supervision, review_interval_seconds: value } });
    }
  };

  return <div className="flex h-full min-h-0 flex-col">
    <header className="shrink-0 px-6 pb-4 pt-6">
      <h1 className="flex items-center gap-2 text-2xl font-semibold" style={{ color: 'var(--fg-85)' }}>
        <FlaskConical className="h-5 w-5" />实验性功能
      </h1>
      <p className="mt-2 text-sm" style={{ color: 'var(--fg-secondary)' }}>全局设置，更改后自动保存。</p>
    </header>
    <div className="custom-scrollbar min-h-0 flex-1 space-y-4 overflow-y-auto px-6 pb-6">
      {error ? <p role="alert" className="text-sm" style={{ color: 'var(--destructive)' }}>{error}</p>
        : !config ? <p className="text-sm" style={{ color: 'var(--fg-secondary)' }}>加载中…</p>
        : <>
          <section className="max-w-[760px] rounded-xl p-4" style={{ border: '0.5px solid var(--border)' }}>
            <label className="flex items-center justify-between gap-6">
              <span>
                <span className="block text-base font-medium" style={{ color: 'var(--fg-85)' }}>跨轮只保留问答</span>
                <span className="mt-1 block text-sm leading-5" style={{ color: 'var(--fg-secondary)' }}>仅影响新建对话。开启后，跨轮只发送用户输入和助手最终回答，本轮工具调用照常。已有对话及其分支始终沿用原模式。</span>
              </span>
              <Switch aria-label="跨轮只保留问答" checked={config.dialogue_history_only} disabled={saving}
                onCheckedChange={enabled => void save({ dialogue_history_only: enabled })} />
            </label>
          </section>
          <section className="max-w-[760px] rounded-xl p-4" style={{ border: '0.5px solid var(--border)' }}>
            <h2 className="text-base font-medium" style={{ color: 'var(--fg-85)' }}>逐轮监督执行</h2>
            <p className="mt-1 text-sm" style={{ color: 'var(--fg-secondary)' }}>执行者每轮结束后固定交给监督者审查，由监督者决定下一轮；不使用持久目标自动续跑。</p>
            <label className="flex items-center justify-between gap-6 py-4">
              <span className="min-w-0">
                <span className="block text-sm font-medium" style={{ color: 'var(--fg-85)' }}>执行中定时复核</span>
                <span className="mt-1 block text-sm leading-5" style={{ color: 'var(--fg-secondary)' }}>运行期间检查进展与路线，不启动并发执行轮次；停止后不自动恢复。</span>
              </span>
              <Switch aria-label="执行中定时复核" checked={config.supervision.timed_review} disabled={saving} onCheckedChange={enabled => void save({ supervision: { ...config.supervision, timed_review: enabled } })} />
            </label>
            <label className="mt-2 flex items-center justify-between gap-6 border-t pt-4 text-sm" style={{ borderColor: 'var(--border)', color: 'var(--fg-secondary)' }}>
              <span>复核间隔<span className="mt-1 block">监督轮次结束后，执行仍在进行时重新计时。</span></span>
              <span className="flex shrink-0 items-center gap-2">
                <Input className="w-24" aria-label="复核间隔" type="number" min={1} step={1} value={interval}
                  disabled={saving || !config.supervision.timed_review} onChange={event => setInterval(event.target.value)}
                  onBlur={saveInterval} onKeyDown={event => { if (event.key === 'Enter') event.currentTarget.blur(); }} />s
              </span>
            </label>
          </section>
        </>}
    </div>
  </div>;
}
