import type { Message } from '../types.ts';
import { object } from './transcript.ts';

export const reasoningTypes: ReadonlySet<string> = new Set(['thinking', 'reasoning', 'Reasoning', 'reasoning_text', 'reasoning_summary_text',
  'redacted_thinking', 'thinking_delta', 'reasoning_delta', 'reasoning_content', 'thought']);
const fields = ['thinking', 'reasoning', 'reasoning_content', 'reasoningText', 'reasoningOpaque',
  'reasoning_text', 'reasoning_summary_text', 'reasoning_details', 'reasoningContent', 'thinkingSignature'];

export function isReasoningPart(value: unknown): boolean {
  const part = object(value);
  return reasoningTypes.has(String(part.type)) || part.thought === true || part.channel === 'analysis' || part.phase === 'analysis';
}

function cleanFields<T extends Record<string, unknown>>(value: T): T {
  if (!fields.some(key => Object.hasOwn(value, key))) return value;
  const clean = { ...value };
  for (const key of fields) delete clean[key];
  return clean;
}

/** Only traverse assistant content blocks. Tool inputs, outputs and literal text are opaque. */
function visibleParts(parts: unknown[], analysis: boolean): unknown[] {
  const visible = parts.flatMap((part): unknown[] => {
    const block = object(part);
    if (['tool_use','tool-call','tool_call','toolCall','function_call','custom_tool_call',
      'tool_result','tool-result','toolResult','function_call_output','custom_tool_call_output'].includes(String(block.type))) return [part];
    if (isReasoningPart(part)) return [];
    if (Array.isArray(block.content)) {
      const content = visibleParts(block.content, analysis);
      if (!content.length) return [];
      const clean = cleanFields(block);
      return [content === block.content ? clean : { ...clean, content }];
    }
    if (analysis) return [];
    if (!part || typeof part !== 'object') return [part];
    const clean = cleanFields(block);
    if (clean !== block && !clean.text && !clean.content && !clean.summary) return [];
    return [clean];
  });
  return visible.length === parts.length && visible.every((part,i) => part === parts[i]) ? parts : visible;
}

export function withoutReasoning(message: Message, envelope?: unknown): Message {
  if (message.role !== 'assistant') return message;
  const analysis = isReasoningPart(message) || (envelope !== undefined && isReasoningPart(envelope));
  const clean = cleanFields(message);
  if (!analysis && !Array.isArray(clean.content)) return clean;
  const content = Array.isArray(clean.content) ? visibleParts(clean.content, analysis) : '';
  if (analysis) {
    const { summary, summary_text, text, rawContent, ...rest } = clean;
    return { ...rest, content };
  }
  return content === clean.content ? clean : { ...clean, content };
}
