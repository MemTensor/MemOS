import { createReadStream } from 'node:fs';
import { PayloadTooLarge, maxBodyBytes } from '../adapters/_shared/client.ts';

type AddMaterial = { spaceId?: string } & ({ text: string } | { input: object });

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

export async function readAddArgs(args: string[]): Promise<AddMaterial> {
    let text: string | undefined, file: string | undefined, spaceId: string | undefined;
    for (let i = 0; i < args.length; i++) {
        const arg = args[i]!;
        if (arg === '--space-id' || arg === '--input') {
            const value = args[++i];
            if (!value?.trim() || value.startsWith('--')) throw new Error(`${arg} requires a valid argument value`);
            if (arg === '--space-id') {
                if (spaceId !== undefined) throw new Error('--space-id may appear only once');
                spaceId = value.trim();
            } else {
                if (file !== undefined) throw new Error('--input may appear only once');
                file = value;
            }
        } else {
            if (arg.startsWith('--') || !arg.trim() || text !== undefined) throw new Error('Usage: memos add <content> or memos add --input <JSON file or ->');
            text = arg;
        }
    }
    if ((text === undefined) === (file === undefined)) throw new Error('Choose either text content or --input');
    const target = spaceId === undefined ? {} : { spaceId };
    if (file === undefined) return { ...target, text: text! };
    const input = await readJson(file);
    if (!input || typeof input !== 'object' || Array.isArray(input)) throw new Error('--input requires a JSON object containing messages or conclusions');
    return { ...target, input };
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
