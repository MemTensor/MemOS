import { createHash, randomUUID } from 'node:crypto';
import { open, unlink, type FileHandle } from 'node:fs/promises';
import { join } from 'node:path';
import type { IncomingHttpHeaders, IncomingMessage, ServerResponse } from 'node:http';
import { maxBodyBytes, PayloadTooLarge } from '../adapters/_shared/payload-limit.ts';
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

async function readVerified(state: PartialCapture, signal: AbortSignal) {
    const hash = createHash('sha256'), decoder = new TextDecoder('utf-8', { fatal: true });
    let text = '', length = 0;
    for await (const chunk of state.file.createReadStream({ start: 0, autoClose: false, signal })) {
        length += chunk.length;
        hash.update(chunk);
        text += decoder.decode(chunk, { stream: true });
    }
    if (length !== state.total || state.digest && hash.digest('hex') !== state.digest)
        throw new CaptureTransferError(400, 'Capture checksum mismatch');
    return text + decoder.decode();
}

const legacyFrame = 2 * 1024 ** 2;
const maxBufferedBytes = 32 * 1024 ** 2;
const maxBufferedRequests = 8;
// Reserve the entire segmented event from its first frame through final dispatch.
// This bounds temporary storage and aggregate encoded input, not parsed JS heap size.
const maxTransferBytes = 2 * maxBufferedBytes;

function frameInfo(headers: IncomingHttpHeaders) {
    const id = headers['x-memos-transfer'], digest = headers['x-memos-sha256'];
    const range = /^bytes (\d+)-(\d+)\/(\d+)$/.exec(String(headers['content-range']));
    const [start, end, total] = range?.slice(1).map(Number) ?? [];
    const legacy = headers['x-memos-api-version'] === '18';
    const frame = legacy ? legacyFrame : maxBodyBytes;
    const length = end - start + 1;
    if (typeof id !== 'string' || !/^[a-f0-9-]{36}$/.test(id) || !range
        || ![start, end, total].every(Number.isSafeInteger) || total <= frame || length <= 0
        || length !== Math.min(frame, total - start)
        || (legacy ? digest !== undefined : typeof digest !== 'string' || !/^[a-f0-9]{64}$/.test(digest)))
        throw new CaptureTransferError(400, 'Invalid capture range or checksum');
    return { id, start, total, length, digest: digest as string | undefined };
}

// Reserve a single wire buffer before consuming the stream, including chunked bodies.
function readPayload(req: IncomingMessage, capacity: number, signal: AbortSignal) {
    return new Promise<Buffer>((resolve, reject) => {
        const buffer = Buffer.allocUnsafe(capacity);
        let bytes = 0;
        const cleanup = () => {
            req.off('data', data).off('end', end).off('error', fail).off('aborted', abort);
            signal.removeEventListener('abort', abort);
        };
        function fail(error: Error) { cleanup(); reject(error); }
        function abort() { fail(signal.reason ?? new CaptureTransferError(408, 'Request interrupted')); }
        function end() { cleanup(); resolve(buffer.subarray(0, bytes)); }
        function data(chunk: Buffer) {
            if (bytes + chunk.length > capacity) {
                fail(capacity === maxBodyBytes ? new PayloadTooLarge() : new CaptureTransferError(400, 'Invalid capture length'));
                return;
            }
            bytes += chunk.copy(buffer, bytes);
        }
        signal.addEventListener('abort', abort, { once: true });
        req.on('data', data).once('end', end).once('error', fail).once('aborted', abort);
    });
}

export function captureTransfers(directory: string, maxConcurrent: number, checkSpace: () => void) {
    // A null slot keeps the ID and byte reservation through I/O, close and final dispatch.
    const pending = new Map<string, PartialCapture | null>();
    const handlers = new WeakMap<IncomingMessage, () => void>();
    const waiters = new Set<() => void>();
    let buffered = 0, reserved = 0, active = 0, closed = false;
    let writing = Promise.resolve();
    // The admission limit bounds this chain. File close uses the same slot as its write.
    function serial<T>(operation: () => Promise<T>) {
        const work = writing.then(operation);
        writing = work.then(() => {}, () => {});
        return work;
    }
    function waitForTransfers(ms: number) {
        if (!pending.size) return Promise.resolve();
        return new Promise<void>(resolve => {
            const done = () => { clearTimeout(timer); waiters.delete(done); resolve(); };
            const timer = setTimeout(done, ms);
            waiters.add(done);
        });
    }
    function release(id: string, total: number) {
        pending.delete(id);
        reserved -= total;
        if (!pending.size) for (const done of waiters) done();
    }
    function discard(id: string) {
        const state = pending.get(id);
        if (!state) return;
        clearTimeout(state.timer);
        pending.set(id, null);
        void serial(() => state.file.close()).catch(() => {}).finally(() => release(id, state.total));
    }
    function matches(state: PartialCapture, frame: ReturnType<typeof frameInfo>) {
        return state.total === frame.total && state.offset === frame.start && state.digest === frame.digest;
    }
    function continues(headers: IncomingHttpHeaders) {
        try {
            const frame = frameInfo(headers), state = pending.get(frame.id);
            return !!state && matches(state, frame);
        } catch { return false; }
    }
    async function accept(frame: ReturnType<typeof frameInfo>, load: () => Promise<Buffer>, signal: AbortSignal) {
        const { id, start, total, length, digest } = frame;
        let state = pending.get(id);
        if (!start) reserved += total;
        clearTimeout(state?.timer);
        pending.set(id, null);
        try {
            const payload = await load();
            if (payload.length !== length) throw new CaptureTransferError(400, 'Invalid capture length');
            return await serial(async () => {
                signal.throwIfAborted();
                if (closed) throw new CaptureTransferError(408, 'Capture transfer interrupted');
                checkSpace();
                state ??= {file: await temporaryFile(directory), total, offset: 0, digest};
                await state.file.writeFile(payload, { signal });
                signal.throwIfAborted();
                state.offset += payload.length;
                if (state.offset === total) return await readVerified(state, signal);
                if (closed) throw new CaptureTransferError(408, 'Capture transfer interrupted');
                state.timer = setTimeout(() => discard(id), contextWorkMs).unref();
                pending.set(id, state);
                return state.offset;
            });
        } finally {
            const finished = state;
            if (finished && pending.get(id) === null) await serial(() => finished.file.close());
        }
    }
    async function read(req: IncomingMessage, res: ServerResponse, transfer: boolean) {
        const frame = transfer ? frameInfo(req.headers) : undefined;
        const declared = Number(req.headers['content-length'] ?? frame?.length ?? maxBodyBytes);
        if (frame && declared !== frame.length) throw new CaptureTransferError(400, 'Invalid capture length');
        const large = frame !== undefined || declared >= legacyFrame;
        const continuing = frame && frame.start > 0;
        if (frame) {
            const state = pending.get(frame.id);
            if (state === null || (state ? !matches(state, frame) : continuing))
                throw new CaptureTransferError(409, 'Unexpected capture offset or identity');
            if (frame.total > maxTransferBytes) throw new CaptureTransferError(413, 'Capture exceeds the segmented event limit');
            if (closed || (!state && (pending.size >= maxConcurrent || reserved + frame.total > maxTransferBytes)))
                throw new CaptureTransferError(503, 'Capture transfer capacity busy');
        }
        // Keep one full-size frame available for an existing transfer. Small hooks and
        // searches do not compete for these large-body admission slots.
        const reserve = !continuing && (pending.size || frame) ? 1 : 0;
        if (large && (active + reserve >= maxBufferedRequests || buffered + declared + reserve * maxBodyBytes > maxBufferedBytes))
            throw new CaptureTransferError(503, 'Capture transfer capacity busy');
        const deadline = Number(req.headers['x-memos-deadline-at'] ?? Infinity);
        if (Number.isNaN(deadline)) throw new CaptureTransferError(400, 'Invalid context preparation deadline');
        const ms = Math.min(contextWorkMs, deadline - Date.now());
        if (!(ms > 0)) throw new CaptureTransferError(408, 'Request deadline expired');
        if (large) { active++; buffered += declared; }
        const controller = new AbortController();
        const abort = () => controller.abort(new CaptureTransferError(408, 'Capture transfer interrupted or timed out'));
        const timer = setTimeout(abort, ms).unref();
        res.once('close', abort);
        const {signal} = controller;
        const load = () => readPayload(req, declared, signal);
        const work = frame ? accept(frame, load, signal) : load().then(buffer => buffer.toString('utf8'));
        // Neither a disconnected socket nor a completed read releases the budget:
        // both real I/O (including close) and the handler must have settled.
        const settled = work.finally(() => {
            clearTimeout(timer);
            res.off('close', abort);
        });
        if (large) {
            // Only an acknowledged intermediate offset keeps the reservation between requests.
            const ioDone = settled.then(value => typeof value === 'number', () => false);
            handlers.set(req, () => void ioDone.then(partial => {
                active--;
                buffered -= declared;
                if (frame && !partial) release(frame.id, frame.total);
            }));
        }
        return Promise.race([settled, new Promise<never>((_, reject) => {
            signal.addEventListener('abort', () => reject(signal.reason), {once:true});
        })]);
    }
    function finish(req: IncomingMessage) {
        handlers.get(req)?.();
        handlers.delete(req);
    }
    return { read, finish, continues, waitForTransfers, close: () => {
        closed = true;
        for (const id of pending.keys()) discard(id);
    }};
}
