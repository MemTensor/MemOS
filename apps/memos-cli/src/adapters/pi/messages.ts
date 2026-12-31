import type { Message } from '../types.ts';
import { object } from '../_shared/transcript.ts';
import { toolCall } from '../_shared/message-content.ts';

/** Pi/Prime emit tool execution events outside message envelopes. */
export function executionMessage(raw: Record<string, unknown>): Message | undefined {
  if (typeof object(raw.message).role === 'string') return;
  if (raw.type === 'tool_execution_start') return toolCall(raw.toolCallId, raw.toolName, raw.args);
  if (raw.type !== 'tool_execution_end') return undefined;
  const result = object(raw.result);
  const content = result.content ?? raw.result ?? '';
  return { role: 'tool', content: typeof content === 'string' || Array.isArray(content) ? content : JSON.stringify(content), tool_call_id: raw.toolCallId,
    ...(raw.toolName !== undefined ? { name: raw.toolName } : {}), ...(raw.args !== undefined ? { tool_input: raw.args } : {}), ...(raw.isError !== undefined ? { isError: raw.isError } : {}) };
}
