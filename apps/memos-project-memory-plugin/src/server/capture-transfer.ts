import { createHash, randomUUID } from 'node:crypto';
import { open, unlink, type FileHandle } from 'node:fs/promises';
import { join } from 'node:path';
import type { IncomingHttpHeaders } from 'node:http';
import { maxBodyBytes } from '../adapters/_shared/client.ts';
import { contextWorkMs } from '../adapters/_shared/deadline.ts';

type PartialCapture = { file: FileHandle; total: number; offset: number; digest?: string; timer?: NodeJS.Timeout };

export class CaptureTransferError extends Error {
    readonly status: number;
    constructor(status: number, message: string) { super(message); this.status = status; }
}

async function temporaryFile(directory: string) {
    const path = join(directory, '.capture-' + randomUUID());
    const file = await open(path, 'wx+', 0o600);
    // An anonymous file cannot expose a partial conversation after a crash.
    try { await unlink(path); }
    catch (error) { await file.close(); throw error; }
    return file;
}

async function readVerified(state: PartialCapture) {
    const hash = createHash('sha256'), decoder = new TextDecoder('utf-8', { fatal: true });
    let text = '', length = 0;
    for await (const chunk of state.file.createReadStream({ start: 0, autoClose: false })) {
        length += chunk.length;
        hash.update(chunk);
        text += decoder.decode(chunk, { stream: true });
    }
    if (length !== state.total || state.digest && hash.digest('hex') !== state.digest)
        throw new CaptureTransferError(400, 'Capture checksum mismatch');
    return text + decoder.decode();
}

export function captureTransfers(directory: string, maxConcurrent: number, checkSpace: () => void) {
    // A null slot reserves the ID while async I/O is running. Never accept concurrent writes to it.
    const pending = new Map<string, PartialCapture | null>();
    function discard(id: string) {
        const state = pending.get(id);
        pending.delete(id);
        if (state) {
            clearTimeout(state.timer);
            void state.file.close().catch(() => {});
        }
    }
    async function receive(headers: IncomingHttpHeaders, payload: Buffer) {
        const id = headers['x-memos-transfer'], digest = headers['x-memos-sha256'];
        const range = /^bytes (\d+)-(\d+)\/(\d+)$/.exec(String(headers['content-range']));
        const [start, end, total] = range?.slice(1).map(Number) ?? [];
        // Older resident extensions use 2 MiB frames without a checksum.
        const legacy = headers['x-memos-api-version'] === '18';
        const frame = legacy ? 2 * 1024 ** 2 : maxBodyBytes;
        if (typeof id !== 'string' || !/^[a-f0-9-]{36}$/.test(id) || !range
            || ![start, end, total].every(Number.isSafeInteger) || total <= frame || !payload.length
            || end !== start + payload.length - 1 || payload.length !== Math.min(frame, total - start)
            || (legacy ? digest !== undefined : typeof digest !== 'string' || !/^[a-f0-9]{64}$/.test(digest)))
            throw new CaptureTransferError(400, 'Invalid capture range or checksum');
        let state = pending.get(id);
        if (state === null || (state ? state.total !== total || state.offset !== start || state.digest !== digest : start !== 0))
            throw new CaptureTransferError(409, 'Unexpected capture offset or identity');
        if (!state && pending.size >= maxConcurrent) throw new CaptureTransferError(503, 'Capture transfer capacity busy');
        clearTimeout(state?.timer);
        pending.set(id, null);
        try {
            checkSpace();
            state ??= { file: await temporaryFile(directory), total, offset: 0, digest: digest as string | undefined };
            await state.file.writeFile(payload);
            state.offset += payload.length;
            if (state.offset === total) return await readVerified(state);
            if (!pending.has(id)) throw new CaptureTransferError(503, 'Capture transfer interrupted');
            state.timer = setTimeout(() => discard(id), contextWorkMs).unref();
            pending.set(id, state);
            return state.offset;
        } finally {
            if (!state || pending.get(id) !== state) {
                pending.delete(id);
                await state?.file.close();
            }
        }
    }
    return { receive, close: () => { for (const id of pending.keys()) discard(id); } };
}
