import type { Message, TraceInput } from '../types.ts';
import { isTraceControl } from './bind-records.ts';
import { stripImages } from './image-content.ts';
import { hasTaskContent } from './message-content.ts';
import { normalizeTaskTrace } from './task-trace.ts';

/** One admission rule for native history and live records. Redacted binding
 * controls stay local for attribution and never count as task evidence. */
export function taskRecord<T extends TraceInput>(agentType: string, input: T): (T & {message: Message}) | undefined {
    const control = isTraceControl(input);
    const record = control ? input : stripImages(normalizeTaskTrace(agentType, input));
    if (!record?.message || !control && !hasTaskContent(record.message)) return;
    // normalizeTaskTrace retains adapter-specific source and ordering fields.
    return record as T & {message: Message};
}
