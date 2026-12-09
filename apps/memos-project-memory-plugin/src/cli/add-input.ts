import { createReadStream } from 'node:fs';
import { maxBodyBytes } from '../adapters/_shared/client.ts';

type AddMaterial = { spaceId?: string } & ({ text: string } | { input: object });

async function readJson(path: string): Promise<unknown> {
    const source = path === '-' ? process.stdin : createReadStream(path);
    const chunks: Buffer[] = [];
    let bytes = 0;
    for await (const chunk of source) {
        const buffer = Buffer.isBuffer(chunk) ? chunk : Buffer.from(chunk);
        bytes += buffer.byteLength;
        if (bytes > maxBodyBytes) throw new Error('输入文件或标准输入超过 2 MiB');
        chunks.push(buffer);
    }
    try {
        return JSON.parse(new TextDecoder('utf-8', { fatal: true }).decode(Buffer.concat(chunks, bytes)));
    } catch { throw new Error('请通过 --input 提供有效的 UTF-8 JSON'); }
}

export async function readAddArgs(args: string[]): Promise<AddMaterial> {
    let text: string | undefined, file: string | undefined, spaceId: string | undefined;
    for (let i = 0; i < args.length; i++) {
        const arg = args[i]!;
        if (arg === '--space-id' || arg === '--input') {
            const value = args[++i];
            if (!value?.trim() || value.startsWith('--')) throw new Error(`${arg} 缺少有效的参数值`);
            if (arg === '--space-id') {
                if (spaceId !== undefined) throw new Error('--space-id 只能指定一次');
                spaceId = value.trim();
            } else {
                if (file !== undefined) throw new Error('--input 只能指定一次');
                file = value;
            }
        } else {
            if (arg.startsWith('--') || !arg.trim() || text !== undefined) throw new Error('用法: memos add <正文> 或 memos add --input <JSON文件或 ->');
            text = arg;
        }
    }
    if ((text === undefined) === (file === undefined)) throw new Error('请在一段正文和 --input 之间选择一种输入');
    const target = spaceId === undefined ? {} : { spaceId };
    if (file === undefined) return { ...target, text: text! };
    const input = await readJson(file);
    if (!input || typeof input !== 'object' || Array.isArray(input)) throw new Error('--input 需要包含 messages 或 conclusions 的 JSON 对象');
    return { ...target, input };
}

export async function readCorrectArgs(args: string[]): Promise<AddMaterial> {
    const options: Record<string, string> = {};
    for (let i = 0; i < args.length; i += 2) {
        const key = args[i]!, value = args[i + 1];
        if (!['--memory-id', '--input', '--space-id'].includes(key) || !value?.trim() || value.startsWith('--') || Object.hasOwn(options, key))
            throw new Error('用法: memos correct --memory-id <Memory ID> --input <JSON文件或 -> [--space-id <已绑定的 Space ID>]');
        options[key] = value;
    }
    const memoryId = options['--memory-id']?.trim(), file = options['--input'];
    if (!memoryId || !file) throw new Error('correct 需要 --memory-id 和 --input');
    const source = await readJson(file);
    if (!source || typeof source !== 'object' || Array.isArray(source)) throw new Error('修订 JSON 需要非空 content 和 reason 字符串');
    const correction = source as Record<string, unknown>;
    if (Object.keys(correction).some(key => key !== 'content' && key !== 'reason')
        || typeof correction.content !== 'string' || !correction.content.trim()
        || typeof correction.reason !== 'string' || !correction.reason.trim()) throw new Error('修订 JSON 仅支持非空 content 和 reason 字符串');
    return {
        ...(options['--space-id'] ? { spaceId: options['--space-id'].trim() } : {}),
        input: { messages: [{ role: 'user', content: `记忆修订\n原记忆 ID：${memoryId}\n修订内容：${correction.content}\n修订原因：${correction.reason}` }] },
    };
}
