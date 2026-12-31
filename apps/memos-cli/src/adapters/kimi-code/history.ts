import { isoTime, object } from '../_shared/transcript.ts';

// Kimi's v2 journal timestamps the outer record, including tool results with no inner clock.
const wireTypes = new Set(['context.append_message', 'context.append_loop_event', 'turn.prompt', 'turn.ended',
  'turn.end', 'turn.completed', 'turn.finished', 'prompt.completed', 'tool.call.started', 'tool.call', 'tool.result', 'content.part']);

export function historyTime(raw: Record<string, unknown>): string | undefined {
  const message = object(raw.message), data = object(raw.data);
  return isoTime(message.chat_time) ?? isoTime(message.timestamp) ?? isoTime(raw.timestamp) ?? isoTime(data.timestamp)
    ?? (wireTypes.has(String(raw.type)) ? isoTime(raw.time) : undefined);
}
