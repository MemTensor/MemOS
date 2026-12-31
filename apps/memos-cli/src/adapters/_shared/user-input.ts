import { isInjected } from './task-trace.ts';
import { object } from './transcript.ts';

/** Preserve user text verbatim; model/runtime blocks are never retrieval queries. */
export function userInputText(value: string | unknown[]): string {
  const text = typeof value === 'string' ? value : value.flatMap(part => {
    const block = object(part);
    return !isInjected(block) && block.ignored !== true && block.synthetic !== true && block.isSynthetic !== true
      && ['text', 'input_text'].includes(String(block.type)) && typeof block.text === 'string'
      ? [block.text] : [];
  }).join('\n');
  return text.trim() ? text : '';
}
