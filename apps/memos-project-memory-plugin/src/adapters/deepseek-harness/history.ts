import type { Message, TraceInput } from '../types.ts';
import { toolCall } from '../_shared/message-content.ts';
import { asMessage, isoTime, object } from '../_shared/transcript.ts';

/** DSH session events use epoch milliseconds; a receipt timestamp is not a source clock. */
export function historyTime(raw: Record<string, unknown>): string | undefined {
  if (typeof raw.time === 'number' && Number.isFinite(raw.time)) {
    const date = new Date(raw.time);
    if (Number.isFinite(date.getTime())) return date.toISOString();
  }
  return isoTime(object(raw.message).chat_time) ?? isoTime(object(object(raw.data).message).chat_time);
}

export function harnessMessage(record: TraceInput): TraceInput | undefined {
  const raw = object(record.raw), data = object(raw.data);
  let message: Message | undefined;
  if (typeof object(raw.message).role === 'string') {
    message = asMessage(raw);
  } else if (raw.type === 'tool/call') {
    message = toolCall(data.callId, data.name, data.arguments);
  } else if (raw.type === 'user/message') {
    message = asMessage(data);
  } else if (raw.type === 'assistant/message' || raw.type === 'tool/result') {
    message = asMessage(data.message ?? data);
  } else if (!raw.type) {
    message = asMessage(raw);
  } else {
    return undefined;
  }
  if (message?.role === 'user' && object(message.source).kind !== 'user') return undefined;
  if (!message) return;
  return { ...record, message, sourceId: typeof message.id === 'string' ? `message:${message.id}` : record.sourceId };
}
