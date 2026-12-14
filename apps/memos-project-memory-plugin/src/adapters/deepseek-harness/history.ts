import { isoTime, object } from '../_shared/transcript.ts';

/** DSH session events use epoch milliseconds; a receipt timestamp is not a source clock. */
export function historyTime(raw: Record<string, unknown>): string | undefined {
  if (typeof raw.time === 'number' && Number.isFinite(raw.time)) {
    const date = new Date(raw.time);
    if (Number.isFinite(date.getTime())) return date.toISOString();
  }
  return isoTime(object(raw.message).chat_time) ?? isoTime(object(object(raw.data).message).chat_time);
}
