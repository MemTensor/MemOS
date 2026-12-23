import { createReadStream } from 'node:fs';
import { PayloadTooLarge, maxBodyBytes } from '../adapters/_shared/client.ts';
import { normalizeMessages } from '../attachments/normalize.ts';

type AddMaterial = { spaceId?: string } & ({ text: string } | { input: object });
export type AddOptions = { absolutePathsOnly?: boolean };
export const addUsage = 'memos add [<content>] [--attach <path or URL>...]... | memos add --input <JSON file or ->';

async function readJson(path: string): Promise<unknown> {
    const source = path === '-' ? process.stdin : createReadStream(path);
    const chunks: Buffer[] = [];
    let bytes = 0;
    for await (const chunk of source) {
        const buffer = Buffer.isBuffer(chunk) ? chunk : Buffer.from(chunk);
        bytes += buffer.byteLength;
        if (bytes > maxBodyBytes) throw new PayloadTooLarge('Input file or stdin');
        chunks.push(buffer);
    }
    try {
        return JSON.parse(new TextDecoder('utf-8', { fatal: true }).decode(Buffer.concat(chunks, bytes)));
    } catch { throw new Error('Provide valid UTF-8 JSON through --input'); }
}

export async function readAddArgs(args: string[], options: AddOptions = {}): Promise<AddMaterial> {
    let text: string | undefined, inputPath: string | undefined, spaceId: string | undefined;
    const attachments: string[] = [];
    for (let i = 0; i < args.length; i++) {
        const arg = args[i]!;
        if (arg === '--attach') {
            const start = i;
            while (i + 1 < args.length && !args[i + 1]!.startsWith('--')) {
                const value = args[++i]!;
                if (!value.trim()) throw new Error('--attach requires a nonempty path or URL');
                attachments.push(value);
            }
            if (i === start) throw new Error('--attach requires at least one path or URL');
        } else if (arg === '--space-id' || arg === '--input') {
            const value = args[++i];
            if (!value?.trim() || value.startsWith('--')) throw new Error(`${arg} requires a valid argument value`);
            if (arg === '--space-id') {
                if (spaceId !== undefined) throw new Error('--space-id may appear only once');
                spaceId = value.trim();
            } else {
                if (inputPath !== undefined) throw new Error('--input may appear only once');
                inputPath = value;
            }
        } else {
            if (arg.startsWith('--') || !arg.trim() || text !== undefined) throw new Error('Usage: ' + addUsage);
            text = arg;
        }
    }
    const source = { cwd: process.cwd(), absolutePathsOnly: options.absolutePathsOnly };
    const target = spaceId === undefined ? {} : { spaceId };
    if (inputPath !== undefined) {
        if (text !== undefined || attachments.length) throw new Error('--input cannot be combined with text or --attach');
        const input = await readJson(inputPath);
        if (!input || typeof input !== 'object' || Array.isArray(input)) throw new Error('--input requires a JSON object containing messages or conclusions');
        if ('messages' in input && Array.isArray(input.messages))
            input.messages = await normalizeMessages(input.messages, source);
        return { ...target, input };
    }
    if (!attachments.length) {
        if (text === undefined) throw new Error('Usage: ' + addUsage);
        return { ...target, text };
    }
    const messages = await normalizeMessages([{ role: 'user', content: text ?? '', attachments }], source);
    return { ...target, input: { messages } };
}

export async function readCorrectArgs(args: string[]): Promise<AddMaterial> {
    const options: Record<string, string> = {};
    for (let i = 0; i < args.length; i += 2) {
        const key = args[i]!, value = args[i + 1];
        if (!['--memory-id', '--input', '--space-id'].includes(key) || !value?.trim() || value.startsWith('--') || Object.hasOwn(options, key))
            throw new Error('Usage: memos correct --memory-id <Memory ID> --input <JSON file or -> [--space-id <bound Space ID>]');
        options[key] = value;
    }
    const memoryId = options['--memory-id']?.trim(), file = options['--input'];
    if (!memoryId || !file) throw new Error('correct requires --memory-id and --input');
    const source = await readJson(file);
    if (!source || typeof source !== 'object' || Array.isArray(source)) throw new Error('Correction JSON requires nonempty content and reason strings');
    const correction = source as Record<string, unknown>;
    if (Object.keys(correction).some(key => key !== 'content' && key !== 'reason')
        || typeof correction.content !== 'string' || !correction.content.trim()
        || typeof correction.reason !== 'string' || !correction.reason.trim()) throw new Error('Correction JSON supports only nonempty content and reason strings');
    return {
        ...(options['--space-id'] ? { spaceId: options['--space-id'].trim() } : {}),
        input: { messages: [{ role: 'user', content: `Memory correction\nOriginal memory ID: ${memoryId}\nCorrection: ${correction.content}\nReason: ${correction.reason}` }] },
    };
}
