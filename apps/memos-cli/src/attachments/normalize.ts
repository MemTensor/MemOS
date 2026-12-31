import { maxBodyBytes, PayloadTooLarge } from '../adapters/_shared/payload-limit.ts';
import { attachmentSource, type AttachmentOptions } from './source.ts';

function textBlock(value: unknown): boolean {
    return !!value && typeof value === 'object' && 'type' in value && value.type === 'text'
        && 'text' in value && typeof value.text === 'string'
        && Object.keys(value).every(key => key === 'type' || key === 'text');
}

/** The CLI and MCP share this boundary. Only attachments can initiate local reads. */
export async function normalizeMessages(messages: unknown[], options: AttachmentOptions): Promise<unknown[]> {
    let count = 0, remaining = maxBodyBytes;
    const result: unknown[] = [];
    for (const message of messages) {
        if (!message || typeof message !== 'object' || Array.isArray(message))
            throw new Error('Expected a message object');
        const { attachments, content, ...fields } = message as Record<string, unknown>;
        if (typeof content !== 'string' && !(Array.isArray(content) && content.every(textBlock)))
            throw new Error('Use text for content and put file paths or URLs in messages[].attachments');
        if (attachments === undefined) {
            result.push(message);
            continue;
        }
        if (!Array.isArray(attachments) || !attachments.length ||
            !attachments.every((item): item is string => typeof item === 'string' && !!item.trim()))
            throw new Error('attachments must be a nonempty array of paths or URLs');
        count += attachments.length;
        if (count > 20) throw new Error('At most 20 attachments per request');
        const blocks: unknown[] = Array.isArray(content) ? [...content] : content ? [{ type: 'text', text: content }] : [];
        for (const source of attachments) {
            const { mime, value } = await attachmentSource(source, options, remaining);
            remaining -= Buffer.byteLength(value);
            if (remaining < 0) throw new PayloadTooLarge('Encoded attachments');
            blocks.push(mime.startsWith('image/')
                ? { type: 'image_url', image_url: { url: value } }
                : { type: 'file', file: { file_data: value } });
        }
        result.push({ ...fields, content: blocks });
    }
    if (count && Buffer.byteLength(JSON.stringify(result)) > maxBodyBytes) throw new PayloadTooLarge('Attachment messages');
    return result;
}
