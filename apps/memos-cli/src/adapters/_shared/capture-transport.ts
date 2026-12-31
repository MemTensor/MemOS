import { isDeepStrictEqual } from 'node:util';
import type { AgentEvent, TraceInput } from '../types.ts';

// Only share identical content. Host-specific metadata (e.g. Pi's toolResult role)
// must stay on its original side of the envelope.
function originalContent(record: TraceInput): unknown {
    const raw = record.raw as { message?: { content?: unknown }; content?: unknown } | undefined;
    return raw?.message?.content ?? raw?.content;
}

export function compactCapture(event: AgentEvent) {
    if (!Array.isArray(event?.records)) return event;
    return { ...event, records: event.records.map(record => {
        const content = record?.message?.content;
        if (content == null || !isDeepStrictEqual(content, originalContent(record))) return record;
        return { ...record, message: { ...record.message, content: null }, _memosSharedContent: true };
    }) };
}

export function restoreCapture(event: AgentEvent) {
    if (!Array.isArray(event?.records)) return;
    for (const record of event.records as (TraceInput & { _memosSharedContent?: boolean })[]) {
        if (record?._memosSharedContent !== true) continue;
        const content = originalContent(record);
        if (!record.message || record.message.content !== null || content == null)
            throw new Error('Invalid shared capture content');
        record.message.content = content as typeof record.message.content;
        delete record._memosSharedContent;
    }
}
