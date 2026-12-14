import { isoTime, object } from '../_shared/transcript.ts';

export function historyTime(raw: Record<string, unknown>): string | undefined {
  const message = object(raw.message);
  return isoTime(message.chat_time) ?? isoTime(message.timestamp) ?? isoTime(raw.timestamp);
}
