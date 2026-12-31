import { isDeepStrictEqual } from 'node:util';
import type { Message } from '../adapters/types.ts';
import { object } from '../adapters/_shared/transcript.ts';

/** Only remove a proven duplicate. Legacy raw messages can contain independent source evidence. */
export function encodeTraceRaw(raw: unknown, message: unknown): string {
    const source = object(raw);
    if (!source.message || !isDeepStrictEqual(source.message, message)) return JSON.stringify(raw);
    const { message: _duplicate, ...metadata } = source;
    return JSON.stringify(metadata);
}

/** Restore the in-memory envelope without overwriting a legacy message or changing controls. */
export function readTrace(row: Record<string, unknown>) {
    const message = (typeof row.message === 'string' ? JSON.parse(row.message) : row.message) as Message;
    const raw = object(typeof row.raw === 'string' ? JSON.parse(row.raw) : row.raw);
    return { message, raw: message && message.role !== 'system' && !Object.hasOwn(raw, 'message') ? { ...raw, message } : raw };
}
