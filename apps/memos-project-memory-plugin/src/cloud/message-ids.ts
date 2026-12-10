import { createHash } from 'node:crypto';

/** Project the engineering wire format without rewriting source messages. */
export function cloudMessages<T extends Record<string, unknown>>(messages: T[]): T[] {
    return messages.map(message => {
        const wire = typeof message.id === 'string' && Buffer.byteLength(message.id, 'utf8') > 36
            ? { ...message, id: 'pm_' + createHash('sha256').update('memos-cloud-message-id\0').update(message.id).digest('hex').slice(0, 32) }
            : message;
        const content = wire.content;
        if (wire.role === 'tool' && (typeof content === 'string' && !content.trim()
            || Array.isArray(content) && content.every(part => part?.type === 'text'
                && typeof part.text === 'string' && !part.text.trim()))) {
            // Temporary engineering compatibility: restore empty returns once the API accepts them.
            return { ...wire, content: [{ type: 'text', text: '**' }] };
        }
        // Engineering drops tool_calls when assistant content is a plain string.
        if (wire.role === 'assistant' && Array.isArray(wire.tool_calls) && wire.tool_calls.length
            && (typeof wire.content === 'string' || wire.content === undefined || wire.content === null))
            return { ...wire, content: typeof wire.content === 'string' && wire.content !== '' ? [{ type: 'text', text: wire.content }] : [] };
        return wire;
    });
}
