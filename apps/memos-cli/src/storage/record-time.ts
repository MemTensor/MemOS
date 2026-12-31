import { isoTime } from '../adapters/_shared/transcript.ts';

export function recordTime(raw: unknown): string | undefined {
    if (!raw || typeof raw !== 'object') return undefined;
    const value = raw as Record<string, any>;
    return [value.createdAt, value.message?.chat_time, value.chat_time, value.timestamp, value.time?.created, value.time,
        value.payload?.timestamp, value.message?.timestamp, value.message?.createdAt, value.data?.timestamp,
        value.data?.message?.timestamp, value.info?.time?.created].map(isoTime).find(Boolean);
}
