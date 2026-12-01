import { useEffect, useState, type FormEvent } from 'react';
import { RotateCw } from 'lucide-react';
import { configApi } from '@/api/config';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import type { ConfigData, ModelRetryCategory, ModelRetryConfig } from '@/types/model';

const errorTypes = [
  { key: 'network', label: '网络中断', detail: '连接失败或连接意外断开' },
  { key: 'timeout', label: '请求超时', detail: '连接、等待响应或等待下一段输出超时' },
  { key: 'rate_limit', label: '限流或过载', detail: '请求过于频繁或供应商暂时过载' },
  { key: 'server_error', label: '供应商临时故障', detail: '供应商暂时不可用或处理失败' },
] satisfies { key: ModelRetryCategory; label: string; detail: string }[];

const stages = [
  { key: 'request', label: '请求重发' },
  { key: 'continuation', label: '对话恢复' },
] as const;

export function ModelRetriesSection() {
  const [config, setConfig] = useState<ConfigData | null>(null);
  const [status, setStatus] = useState<'loading' | 'ready' | 'edited' | 'saving' | 'saved' | 'save-error' | 'load-error' | 'unsupported'>('loading');

  useEffect(() => {
    let mounted = true;
    void configApi.get().then(data => {
      if (!mounted) return;
      if (!data.model_retries) {
        setStatus('unsupported');
        return;
      }
      setConfig(data);
      setStatus('ready');
    }).catch(() => { if (mounted) setStatus('load-error'); });
    return () => { mounted = false; };
  }, []);

  const save = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (!config || status === 'saving') return;
    const form = new FormData(event.currentTarget);
    const changes: ModelRetryConfig = { request: {}, continuation: {} };
    for (const { key: stage } of stages) {
      for (const { key: category } of errorTypes) {
        const raw = form.get(`${stage}:${category}`);
        const value = raw === '' ? null : Number(raw);
        if (value !== (config.model_retries[stage][category] ?? null)) changes[stage][category] = value;
      }
    }
    setStatus('saving');
    try {
      if (stages.some(({ key }) => Object.keys(changes[key]).length > 0)) {
        await configApi.update({ model_retries: changes });
        setConfig({ ...config, model_retries: {
          request: { ...config.model_retries.request, ...changes.request },
          continuation: { ...config.model_retries.continuation, ...changes.continuation },
        } });
      }
      setStatus('saved');
    } catch {
      setStatus('save-error');
    }
  };

  const requestDefault = config?.model_transport.max_request_retries;
  const streamDefault = config?.model_transport.max_stream_retries;
  const requestPlaceholder = requestDefault === streamDefault
    ? `默认 ${requestDefault}` : `${requestDefault} 或 ${streamDefault}`;

  return (
    <div className="flex h-full min-h-0 flex-col">
      <header className="shrink-0 px-6 pb-4 pt-6">
        <h1 className="flex items-center gap-2 text-2xl font-semibold" style={{ color: 'var(--fg-85)' }}>
          <RotateCw className="h-5 w-5" />自动重试
        </h1>
        <p className="mt-2 text-sm" style={{ color: 'var(--fg-secondary)' }}>适用于当前服务器上的所有模型供应商。</p>
      </header>
      <div className="custom-scrollbar min-h-0 flex-1 overflow-y-auto px-6 pb-6">
        {!config ? (
          <p role="status" className="text-sm" style={{ color: 'var(--fg-secondary)' }}>
            {status === 'load-error' ? '加载自动重试设置失败，请重新打开此页。'
              : status === 'unsupported' ? '此服务器尚不支持按错误类型配置自动重试。' : '加载中…'}
          </p>
        ) : (
          <form onSubmit={event => void save(event)} onChange={() => setStatus('edited')} className="max-w-[760px]">
            <fieldset disabled={status === 'saving'} className="min-w-0">
              <div className="rounded-xl border px-4 pt-3" style={{ borderColor: 'var(--border)' }}>
                <div className="space-y-1 text-sm leading-5" style={{ color: 'var(--fg-secondary)' }}>
                  <p><strong className="font-medium text-foreground">请求重发</strong>：模型尚未输出时，重新发送本次请求。</p>
                  <p><strong className="font-medium text-foreground">对话恢复</strong>：请求无法继续时，从当前对话已保存的进度重试。</p>
                </div>
                <table className="mt-4 w-full text-left text-sm">
                  <thead style={{ color: 'var(--fg-secondary)' }}>
                    <tr>
                      <th scope="col" className="pb-2 font-medium">错误类型</th>
                      {stages.map(({ key, label }) => <th key={key} scope="col" className="w-24 pb-2 text-center font-medium">{label}</th>)}
                    </tr>
                  </thead>
                  <tbody>
                    {errorTypes.map(({ key: category, label, detail }) => (
                      <tr key={category} className="border-t" style={{ borderColor: 'var(--border)' }}>
                        <th scope="row" className="py-3 pr-2 font-medium" style={{ color: 'var(--fg-85)' }}>
                          {label}
                          <span className="mt-1 block font-normal" style={{ color: 'var(--fg-secondary)' }}>{detail}</span>
                        </th>
                        {stages.map(({ key: stage, label: stageLabel }) => (
                          <td key={stage} className="px-1 py-3">
                            <Input
                              name={`${stage}:${category}`} aria-label={`${label}：${stageLabel}`} aria-describedby="model-retry-hint"
                              type="number" min={0} max={Number.MAX_SAFE_INTEGER} step={1}
                              defaultValue={config.model_retries[stage][category] ?? ''}
                              placeholder={stage === 'request' ? requestPlaceholder : '默认 1'}
                              className="text-center tabular-nums"
                            />
                          </td>
                        ))}
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
              <p id="model-retry-hint" className="mt-3 text-sm leading-5" style={{ color: 'var(--fg-secondary)' }}>
                填 0 关闭该项；留空沿用默认总次数。首次尝试不计入。认证失败和无效请求不会按此设置重试。
                {requestDefault !== streamDefault && `请求重发默认普通请求 ${requestDefault} 次、流式请求 ${streamDefault} 次。`}
              </p>
              <div className="mt-4 flex items-center gap-3">
                <Button type="submit" disabled={status !== 'edited' && status !== 'save-error'}>
                  {status === 'saving' ? '保存中…' : '保存更改'}
                </Button>
                <span role="status" className="text-sm" style={{ color: status === 'save-error' ? 'var(--destructive)' : 'var(--fg-secondary)' }}>
                  {status === 'saved' ? '已保存' : status === 'save-error' ? '保存失败，请重试。' : ''}
                </span>
              </div>
            </fieldset>
          </form>
        )}
      </div>
    </div>
  );
}
