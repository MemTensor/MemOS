import { isoTime, object } from '../_shared/transcript.ts';

/** Pi entries own the ISO timestamp; numeric event time fields belong to other hosts. */
export function historyTime(raw: Record<string, unknown>): string | undefined {
  return isoTime(object(raw.message).chat_time) ?? isoTime(raw.timestamp);
}
