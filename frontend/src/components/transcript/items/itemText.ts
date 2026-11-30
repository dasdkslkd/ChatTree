import type { TranscriptItem } from '../../../types/transcript';

export function getItemText(item: TranscriptItem, fallback = ''): string {
  const candidates = (() => {
    switch (item.type) {
      case 'user_message':
      case 'sidebar_notification':
      case 'assistant_answer':
      case 'task_notification':
      case 'compact':
        return [item.content];
      case 'plan_approval':
        return [item.plan, item.feedback];
      case 'plan_question':
        return [...item.questions.map((entry) => entry.question), ...(item.answers ?? [])];
      case 'tool_approval':
        return [item.args_preview, item.result_preview];
      case 'assistant_process':
      case 'run_status':
        return [item.message];
      default:
        return [];
    }
  })();
  return candidates.find((value): value is string => typeof value === 'string' && value.trim().length > 0) || fallback;
}

