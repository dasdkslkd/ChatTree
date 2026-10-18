import { parseMarkdown } from '../utils/markdownParser';

self.onmessage = ({ data }: MessageEvent<{ id: number; source: string }>) => {
  self.postMessage({ id: data.id, ...parseMarkdown(data.source) });
};
