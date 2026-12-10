import { get_encoding, type Tiktoken } from 'tiktoken';
import { boundedMessageId } from '../adapters/_shared/transcript.ts';
import { createHash } from 'node:crypto';
import { isDeepStrictEqual } from 'node:util';
import { cloudMessages } from './message-ids.ts';
import type { Message } from '../adapters/types.ts';

export const uploadFragmentKey = '_memosUploadFragment';
type Fragment = { source: Omit<Message, 'content'>; key: string; start: number; end: number; total: number };
type UploadRow = { message: Message; conversationId?: unknown };
let tokenizer: Tiktoken | undefined;
let maximumTokenBytes: number | undefined;

/** Use ordinary cl100k_base text tokens, including literal special-marker strings. */
export function countUploadText(text: string): number {
    tokenizer ??= get_encoding('cl100k_base');
    return tokenizer.encode_ordinary(text).length;
}

function textTokens(value: unknown): number {
    if (typeof value === 'string') return countUploadText(value);
    if (Array.isArray(value)) return value.reduce((sum, part) => sum + textTokens(part), 0);
    if (value && typeof value === 'object') {
        const block = value as Record<string, unknown>;
        return textTokens(block.text ?? block.thinking ?? block.content ?? '');
    }
    return 0;
}
/** Count message prose, reasoning, function names and arguments; routing/JSON syntax is not prose. */
export function uploadTokens(messages: Message[]): number {
    return cloudMessages(messages).reduce((sum, message) => sum + textTokens(message.content)
        + textTokens(message.reasoning_content ?? message.thinking ?? message.reasoning)
        + (message.tool_calls ?? []).reduce<number>((total, value) => {
            const call = value as { function?: { name?: string; arguments?: unknown } };
            const args = call.function?.arguments;
            return total + textTokens(call.function?.name) + textTokens(typeof args === 'string' ? args : args === undefined ? '' : JSON.stringify(args));
        }, 0), 0);
}
export function uploadFragment(message: Message): Fragment | undefined {
    const value = message[uploadFragmentKey];
    return value && typeof value === 'object' ? value as Fragment : undefined;
}
function source(message: Message): Fragment {
    const prior = uploadFragment(message);
    if (prior) return prior;
    const { content, [uploadFragmentKey]: _, ...metadata } = message;
    return { source: metadata, key: createHash('sha256').update(JSON.stringify(message)).digest('hex'),
        start: 0, end: typeof content === 'string' ? content.length : 0, total: typeof content === 'string' ? content.length : 0 };
}
function part(message: Message, text: string, start: number, end: number): Message {
    const root = source(message), metadata = { ...root.source };
    // A function call occurs once; subsequent fragments carry only its prose continuation.
    if (start > 0) delete metadata.tool_calls;
    const id = root.source.id ?? root.key;
    return { ...metadata, role: String(metadata.role), content: text, id: boundedMessageId(`${id}:upload:${start}-${end}`),
        [uploadFragmentKey]: { ...root, start, end } };
}

/** Recover complete source messages from durable receipts, even when pieces arrived in different batches. */
export function restoreUploadFragments(messages: Message[]): Message[] {
    const groups = new Map<string, Message[]>(), ordered: (Message | Message[])[] = [];
    for (const message of messages) {
        const fragment = uploadFragment(message);
        if (!fragment) { ordered.push(message); continue; }
        const key = JSON.stringify([fragment.key, fragment.source, fragment.total]);
        let group = groups.get(key);
        if (!group) { group = []; groups.set(key, group); ordered.push(group); }
        group.push(message);
    }
    return ordered.flatMap(item => {
        if (!Array.isArray(item)) return [item];
        const group = item;
        group.sort((a, b) => uploadFragment(a)!.start - uploadFragment(b)!.start);
        let content = '', end = 0, valid = true;
        for (const message of group) {
            const fragment = uploadFragment(message)!;
            if (typeof message.content !== 'string' || message.content.length !== fragment.end - fragment.start || fragment.start > end) { valid = false; break; }
            const overlap = Math.max(0, end - fragment.start);
            if (content.slice(fragment.start, Math.min(end, fragment.end)) !== message.content.slice(0, overlap)) { valid = false; break; }
            content += message.content.slice(overlap); end = Math.max(end, fragment.end);
        }
        const root = uploadFragment(group[0]!)!;
        return valid && end === root.total ? [{ ...root.source, role: String(root.source.role), content }] : group;
    });
}

/** Subtract only matching, durably queued/received source ranges. Never resend a covered text prefix. */
export function pendingUploadRows<T extends UploadRow>(rows: T[], receipts: Message[]): T[] {
    return rows.flatMap(row => {
        const message = row.message;
        if (typeof message.content !== 'string') return [row];
        const root = source(message), text = message.content;
        const ranges = receipts.flatMap(receipt => {
            const range = uploadFragment(receipt);
            if (!range || range.key !== root.key || !isDeepStrictEqual(range.source, root.source) || range.total !== root.total || typeof receipt.content !== 'string') return [];
            const start = Math.max(root.start, range.start), end = Math.min(root.end, range.end);
            return end > start && text.slice(start - root.start, end - root.start) === receipt.content.slice(start - range.start, end - range.start) ? [[start, end]] : [];
        }).sort((a, b) => a[0]! - b[0]!);
        if (!ranges.length) return [row];
        const missing: T[] = []; let cursor = root.start;
        for (const [start, end] of ranges) {
            if (start! > cursor) missing.push({ ...row, message: part(message, text.slice(cursor - root.start, start! - root.start), cursor, start!) });
            cursor = Math.max(cursor, end!);
        }
        if (cursor < root.end) missing.push({ ...row, message: part(message, text.slice(cursor - root.start), cursor, root.end) });
        return missing;
    });
}

function splitRow<T extends UploadRow>(row: T, limit: number): T[] {
    const message = row.message;
    if (uploadTokens([message]) <= limit) return [row];
    if (typeof message.content !== 'string') throw new Error('Oversized messages require text projection first; the complete trace has been retained');
    const text = message.content, root = source(message), rows: T[] = [];
    const boundaries = [0];
    for (const character of text) boundaries.push(boundaries[boundaries.length - 1]! + character.length);
    let cursor = 0;
    while (cursor < boundaries.length - 1) {
        const start = boundaries[cursor]!;
        const frame = cloudMessages([part(message, '', root.start + start, root.start + start)])[0]!;
        const overhead = uploadTokens([frame]) - textTokens(frame.content);
        const budget = limit - overhead;
        if (budget <= 0) throw new Error('A tool call exceeds the token limit and cannot be losslessly split into independent calls; the complete trace has been retained');
        let low = cursor + 1, high = boundaries.length - 1, end = cursor;
        while (low <= high) {
            const middle = Math.floor((low + high) / 2);
            const candidate = part(message, text.slice(start, boundaries[middle]), root.start + start, root.start + boundaries[middle]!);
            if (uploadTokens([candidate]) <= limit) {
                end = middle;
                low = middle + 1;
            } else high = middle - 1;
        }
        if (end === cursor) {
            // BPE prefix counts are not monotonic: 删 is two tokens, 删除 is one.
            // Any fitting prefix is bounded by the vocabulary's maximum token byte length.
            maximumTokenBytes ??= tokenizer!.token_byte_values().reduce((maximum, token) => Math.max(maximum, token.length), 0);
            let bytes = 0;
            for (let next = cursor + 1; next < boundaries.length; next++) {
                bytes += Buffer.byteLength(text.slice(boundaries[next - 1], boundaries[next]), 'utf8');
                if (bytes > budget * maximumTokenBytes) break;
                const candidate = part(message, text.slice(start, boundaries[next]), root.start + start, root.start + boundaries[next]!);
                if (uploadTokens([candidate]) <= limit) { end = next; break; }
            }
        }
        if (end === cursor) throw new Error('Content cannot be losslessly split within the available token limit; the complete trace has been retained');
        const offset = boundaries[end]!;
        rows.push({ ...row, message: part(message, text.slice(start, offset), root.start + start, root.start + offset) });
        cursor = end;
    }
    if (!rows.length) throw new Error('A tool call exceeds the token limit; the complete trace has been retained');
    return rows;
}

/** Shared lossless packing for live and historical uploads. Keep a call/result group together when it fits. */
export function splitUploadRows<T extends UploadRow>(rows: T[], limit: number): T[][] {
    if (!Number.isSafeInteger(limit) || limit < 1) throw new Error('The upload token limit must be a positive integer');
    const groups: T[][] = [], pending = new Set<string>(); let group: T[] = [];
    for (const row of rows) {
        group.push(row);
        const scope = String(row.conversationId ?? '');
        for (const call of row.message.tool_calls ?? []) pending.add(JSON.stringify([scope, (call as { id?: unknown }).id]));
        if (row.message.tool_call_id) pending.delete(JSON.stringify([scope, row.message.tool_call_id]));
        if (!pending.size) { groups.push(group); group = []; }
    }
    if (group.length) groups.push(group);
    const batches: T[][] = []; let batch: T[] = [], size = 0;
    for (const group of groups) {
        const units = uploadTokens(group.map(row => row.message)) <= limit ? [group] : group.flatMap(row => splitRow(row, limit).map(piece => [piece]));
        for (const unit of units) {
            const count = uploadTokens(unit.map(row => row.message));
            if (batch.length && size + count > limit) { batches.push(batch); batch = []; size = 0; }
            batch.push(...unit); size += count;
        }
    }
    if (batch.length) batches.push(batch);
    return batches;
}

/** A confirmed server rejection can reveal a stricter effective input budget. */
export function splitRejectedUpload<T extends UploadRow>(rows: T[], limit: number): T[][] {
    try {
        const smaller = splitUploadRows(rows, Math.max(1, Math.min(limit, Math.floor(uploadTokens(rows.map(row => row.message)) / 2))));
        if (smaller.length > 1) return smaller;
    } catch {
        // A smaller estimate must not fragment atomic arguments; try message boundaries instead.
    }
    if (rows.length > 1) {
        const middle = Math.ceil(rows.length / 2);
        return [rows.slice(0, middle), rows.slice(middle)];
    }
    const row = rows[0], text = row?.message.content;
    if (row && typeof text === 'string') {
        const points = Array.from(text);
        if (points.length > 1) {
            const middle = points.slice(0, Math.ceil(points.length / 2)).join('').length;
            const root = source(row.message);
            return [[{ ...row, message: part(row.message, text.slice(0, middle), root.start, root.start + middle) }],
                [{ ...row, message: part(row.message, text.slice(middle), root.start + middle, root.end) }]];
        }
    }
    throw new Error('The cloud still rejects the smallest independent message or structured tool call; the complete trace and rejection receipt have been retained');
}
