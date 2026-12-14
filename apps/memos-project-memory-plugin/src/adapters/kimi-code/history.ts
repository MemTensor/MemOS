import { isoTime, object } from '../_shared/transcript.ts';

export function historyTime(raw: Record<string, unknown>): string | undefined {
  const message = object(raw.message), data = object(raw.data);
  return isoTime(message.chat_time) ?? isoTime(message.timestamp) ?? isoTime(raw.timestamp) ?? isoTime(data.timestamp);
}
