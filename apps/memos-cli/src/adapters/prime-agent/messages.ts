import type { Message } from '../types.ts';
import { object } from '../_shared/transcript.ts';

export function withoutPrimeContext(content: Message['content']): Message['content'] {
  const strip = (text: string) => text.replace(/\n*<memos-project-memory-context>[\s\S]*?<\/memos-project-memory-context>/g, '');
  if (typeof content === 'string') return strip(content);
  return content.map(part => {
    const block = object(part);
    return block.type === 'text' && typeof block.text === 'string' ? { ...block, text: strip(block.text) } : part;
  });
}

export const primeReceiptFields = ['primeNative'];
