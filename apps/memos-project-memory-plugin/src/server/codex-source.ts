import { readdir, stat } from 'node:fs/promises';
import { isAbsolute, join } from 'node:path';
import { createInterface } from 'node:readline';
import { isDeepStrictEqual } from 'node:util';
import { object, textField } from '../adapters/_shared/transcript.ts';
import { openRollout, parseCodexRollout, readCodexRollout } from '../adapters/codex-cli/rollout.ts';
import type { CodexReaderState, CodexSnapshot } from '../adapters/codex-cli/types.ts';
import { recordTime } from '../storage/record-time.ts';

export const archivedRollout = (path: string) => /(?:^|[\\/])archived_sessions(?:[\\/]|$)/.test(path);

type Page = { ordinal: number; owner: string; parentOffset?: number };
export type Header = { page?: Page; path: string; id: string; cwd: string; parent?: string; agentPath?: string; sourceKind: CodexSnapshot['sourceKind'] };

/** A matching session ID alone does not prove that an archive retained its history. */
export function coversSource(replacement: CodexSnapshot, prior: CodexSnapshot): boolean {
    if (replacement.sourcePath === prior.sourcePath || replacement.gaps.length || replacement.turns.some(turn => turn.gaps.some(gap => gap !== 'expired_user'))) return false;
    // Persisted reader states omit undefined optional properties; compare the
    // fresh reader through the same representation on the first recovery pass.
    replacement = JSON.parse(JSON.stringify(replacement)) as CodexSnapshot;
    prior = JSON.parse(JSON.stringify(prior)) as CodexSnapshot;
    const { sourcePath: _oldPath, gaps: _oldGaps, turns: oldTurns, ...oldIdentity } = prior;
    const { sourcePath: _newPath, gaps: _newGaps, turns: newTurns, ...newIdentity } = replacement;
    if (!isDeepStrictEqual(oldIdentity, newIdentity)) return false;
    let turnIndex = 0;
    return oldTurns.every(oldTurn => {
        while (turnIndex < newTurns.length && newTurns[turnIndex]!.nativeTurnId !== oldTurn.nativeTurnId) turnIndex++;
        const next = newTurns[turnIndex++];
        if (!next) return false;
        const { records, expectedChildren, gaps: _gaps, status, completedAt, ...identity } = oldTurn;
        const { records: nextRecords, expectedChildren: nextChildren, gaps: _nextGaps, status: nextStatus, completedAt: nextCompletedAt, ...nextIdentity } = next;
        if (!isDeepStrictEqual(identity, nextIdentity) || (status !== 'running' && status !== nextStatus) || (completedAt !== undefined && completedAt !== nextCompletedAt)) return false;
        let recordIndex = 0;
        if (!records.every(record => {
            while (recordIndex < nextRecords.length && nextRecords[recordIndex]!.sourceId !== record.sourceId) recordIndex++;
            return isDeepStrictEqual(record, nextRecords[recordIndex++]);
        })) return false;
        return expectedChildren.every(child => nextChildren.some(candidate => {
            const { status: oldStatus, ...evidence } = child;
            const { status: newStatus, ...nextEvidence } = candidate;
            // A pending dispatch can acquire an agent ID when its result arrives.
            return (oldStatus === 'pending' || oldStatus === newStatus) && Object.entries(evidence).every(([key, value]) => isDeepStrictEqual(value, nextEvidence[key as keyof typeof nextEvidence]));
        }));
    });
}

/** Desktop writes a new page when resuming paginated history. Its metadata
 * names the exact ordinal and byte offset where the preceding history ends. */
function pageHeader(row: Record<string, unknown>, payload: Record<string, unknown>, id: string): Page | undefined {
    if (payload.history_mode !== 'paginated' || payload.session_id !== id || !Number.isSafeInteger(row.ordinal)) return;
    const window = textField(object(payload.context_window), 'window_id');
    if (!window) return;
    const owner = JSON.stringify([window, payload.creator_account_id, payload.creator_user_id, payload.account_scoped]);
    const ordinal = Number(row.ordinal);
    if (!('history_base' in payload)) return ordinal === 0 ? { ordinal, owner } : undefined;
    const base = object(payload.history_base);
    if (ordinal > 0 && base.thread_id === id && base.end_ordinal_exclusive === ordinal &&
        Number.isSafeInteger(base.end_byte_offset) && Number(base.end_byte_offset) > 0)
        return { ordinal, owner, parentOffset: Number(base.end_byte_offset) };
}

/** Verify both coordinates against the parent's JSONL, including the newline.
 * Never allocate from a host-supplied offset or choose a parent by mtime. */
async function hasPageBoundary(path: string, offset: number, start: number, end: number, progress?: () => void): Promise<boolean> {
    const file = await openRollout(path);
    try {
        const info = await file.stat();
        if (!info.isFile() || info.size < offset) return false;
        const newline = Buffer.alloc(1);
        if ((await file.read(newline, 0, 1, offset - 1)).bytesRead !== 1 || newline[0] !== 10) return false;
        progress?.();
        const input = file.createReadStream({start: 0, end: offset - 1, autoClose: false});
        if (progress) input.on('data', progress);
        let ordinal = start;
        try {
            for await (const line of createInterface({input, crlfDelay: Infinity})) {
                if (ordinal >= end || object(JSON.parse(line)).ordinal !== ordinal++) return false;
            }
            return ordinal === end;
        } finally { input.destroy(); }
    } finally { await file.close(); }
}

async function paginatedToolSnapshot(headers: Header[], snapshots: CodexSnapshot[], progress?: () => void): Promise<CodexSnapshot | undefined> {
    if (headers.length < 2 || headers.some(header => !header.page)) return;
    const pages = headers.map((header, i) => ({ ...header.page!, path: header.path, snapshot: snapshots[i]! }))
        .sort((a, b) => a.ordinal - b.ordinal);
    if (pages[0]!.ordinal !== 0 || pages.some(page => page.owner !== pages[0]!.owner || page.snapshot.gaps.length)) return;
    const turns = new Set<string>();
    for (let i = 0; i < pages.length; i++) {
        const page = pages[i]!;
        for (const turn of page.snapshot.turns) {
            if (turns.has(turn.nativeTurnId) || i < pages.length - 1 && (turn.status === 'running' || !turn.completedAt)) return;
            turns.add(turn.nativeTurnId);
        }
        if (!i) continue;
        const prev = pages[i - 1]!;
        if (!page.parentOffset || page.ordinal <= prev.ordinal) return;
        // A sibling may point into an earlier page even when its ordinal is
        // larger. Every edge must name exactly one parent, the preceding page.
        for (const candidate of pages.slice(0, i)) {
            if (await hasPageBoundary(candidate.path, page.parentOffset, candidate.ordinal, page.ordinal, progress) !== (candidate === prev)) return;
        }
    }
    return pages.at(-1)!.snapshot;
}

export async function sourceHeader(path: string, progress?: () => void): Promise<Header | undefined> {
    const file = await openRollout(path);
    try {
        if (!(await file.stat()).isFile()) return undefined;
        const chunks: Buffer[] = [];
        let size = 0;
        // A session header can contain base instructions considerably larger than 64 KiB.
        while (size < 4 * 1024 * 1024) {
            const bytes = Buffer.alloc(65536);
            const { bytesRead } = await file.read(bytes, 0, bytes.length, size);
            if (!bytesRead) return undefined;
            progress?.();
            const part = bytes.subarray(0, bytesRead), end = part.indexOf(10);
            chunks.push(end < 0 ? part : part.subarray(0, end));
            size += bytesRead;
            if (end < 0) continue;
            const line = Buffer.concat(chunks).toString('utf8');
            const row = object(JSON.parse(line));
            if (row.type !== 'session_meta') return undefined;
            const payload = object(row.payload), spawn = object(object(object(payload.source).subagent).thread_spawn);
            const id = textField(payload, 'id', 'session_id'), cwd = textField(payload, 'cwd');
            if (!id || !cwd || !isAbsolute(cwd)) return undefined;
            return { path, id, cwd, page: pageHeader(row, payload, id), parent: textField(payload, 'parent_thread_id') ?? textField(spawn, 'parent_thread_id'), agentPath: textField(payload, 'agent_path') ?? textField(spawn, 'agent_path'), sourceKind: parseCodexRollout(line + '\n', path).sourceKind };
        }
        return undefined;
    } finally { await file.close(); }
}

/**
 * Native identity evidence only. Each reader owns its caches. Capture planning
 * and active search use this implementation without sharing file operations.
 */
export class CodexSources {
    private lastDiscovery = 0;
    protected headers = new Map<string, Header>();
    protected closed = false;
    private directories = new Map<string, {signature: string; paths: string[]; children: string[]}>();
    protected readonly headerStats = new Map<string, {signature: string; id: string}>();
    private toolReaders = new Map<string, {state: CodexReaderState; snapshot: CodexSnapshot}>();
    readonly roots: string[];
    private readonly progress?: () => void;
    constructor(roots: string[], progress?: () => void) {
        this.roots = roots.filter(root => !archivedRollout(root));
        this.progress = progress;
    }
    protected forgetSource(path: string) {
        this.headers.delete(path);
        this.headerStats.delete(path);
        this.toolReaders.delete(path);
    }
    protected clearSources() {
        this.closed = true;
        this.toolReaders.clear();
        this.directories.clear();
        this.headerStats.clear();
        this.headers.clear();
    }
    /** Directory fingerprints detect new mirrors and pages without reopening every
     * rollout header. Only changed directories need another entry listing. */
    private async discoveredFiles(directory: string, depth = 4): Promise<string[]> {
        try {
            const info = await stat(directory), signature = `${info.dev}:${info.ino}:${info.mtimeMs}`;
            this.progress?.();
            let saved = this.directories.get(directory);
            if (saved?.signature !== signature) {
                const entries = await readdir(directory, {withFileTypes: true});
                this.progress?.();
                saved = {signature,
                    paths: entries.filter(entry => entry.isFile() && /^rollout.*\.jsonl$/.test(entry.name)).map(entry => join(directory, entry.name)),
                    children: depth > 0 ? entries.filter(entry => entry.isDirectory() && !archivedRollout(entry.name)).map(entry => join(directory, entry.name)) : []};
                this.directories.set(directory, saved);
            }
            const paths = [...saved.paths];
            for (const child of saved.children) paths.push(...await this.discoveredFiles(child, depth - 1));
            return paths;
        } catch (error) {
            if (object(error).code !== 'ENOENT') throw error;
            this.directories.delete(directory); return [];
        }
    }
    protected async refreshHeaders(paths: Iterable<string>, forceDiscovery = false) {
        const selected = new Set([...paths].filter(path => !archivedRollout(path)));
        const discover = forceDiscovery || Date.now() - this.lastDiscovery >= 10_000;
        if (discover) {
            this.directories.clear(); this.lastDiscovery = Date.now();
            // Deleted rollouts may have a cached header but no persisted source or pending receipt.
            for (const path of this.headerStats.keys()) selected.add(path);
        }
        for (const root of this.roots) for (const path of await this.discoveredFiles(root)) {
            if (discover || !this.headers.has(path)) selected.add(path);
        }
        let inaccessible: Map<string, unknown> | undefined;
        for (const path of selected) {
            if (this.closed) return;
            const previous = this.headerStats.get(path);
            let sameFile = false;
            try {
                const info = await stat(path), identity = `${info.dev}:${info.ino}:`;
                this.progress?.();
                const signature = identity + `${info.size}:${info.mtimeMs}:${info.ctimeMs}`;
                if (previous?.signature === signature && this.headers.has(path)) continue;
                sameFile = info.ino > 0 && !!previous?.signature.startsWith(identity);
                const header = info.isFile() ? await sourceHeader(path, this.progress) : undefined;
                if (!header) { this.forgetSource(path); continue; }
                if (!sameFile || previous?.id !== header.id) this.toolReaders.delete(path);
                this.headers.set(path, header);
                this.headerStats.set(path, {signature, id:header.id});
            } catch (error) {
                this.forgetSource(path);
                // Only the same file's known owner can narrow an access error. Never
                // use its former header or parsed snapshot to authorize a lookup.
                if (sameFile && previous && object(error).code === 'EACCES') {
                    this.headerStats.set(path, previous);
                    (inaccessible ??= new Map()).set(previous.id, error);
                } else this.checkReadError(error);
            }
        }
        return inaccessible;
    }
    // An inaccessible source cannot be treated as proof of a missing identity.
    protected checkReadError(error: unknown) {
        const code = object(error).code;
        if (code && code !== 'ENOENT') throw error;
    }
    /** The original session header, rather than a tool's cwd, controls activation. */
    async sessionDirectory(nativeSessionId: string): Promise<string | undefined> {
        if (this.closed) return;
        const paths: string[] = [], ancestors = new Set<string>();
        let ancestor: string | undefined = nativeSessionId;
        while (ancestor && !ancestors.has(ancestor)) {
            ancestors.add(ancestor);
            const known = [...this.headers.values()].filter(header => header.id === ancestor);
            paths.push(...known.map(header => header.path));
            ancestor = known[0]?.parent;
        }
        const inaccessible = await this.refreshHeaders(paths);
        const headers = [...this.headers.values()];
        const seen = new Set<string>();
        let id: string | undefined = nativeSessionId;
        while (id && !seen.has(id)) {
            seen.add(id);
            if (inaccessible?.has(id)) this.checkReadError(inaccessible.get(id));
            const candidates = headers.filter(header => header.id === id);
            const header = candidates[0];
            if (!header || candidates.some(candidate => candidate.cwd !== header.cwd || candidate.sourceKind !== header.sourceKind || candidate.parent !== header.parent)) return undefined;
            if (header.sourceKind === 'user') return header.cwd;
            if (header.sourceKind !== 'subagent') return undefined;
            id = header.parent;
        }
        return undefined;
    }
    private async readToolSource(path: string) {
        const prior = this.toolReaders.get(path);
        const read = await readCodexRollout(path, prior?.state, prior?.snapshot, this.progress).catch(error => {
            this.toolReaders.delete(path);
            throw error;
        });
        const snapshot = read.changed || !prior ? JSON.parse(JSON.stringify(read.snapshot)) as CodexSnapshot : prior.snapshot;
        const result = {...read, snapshot};
        this.toolReaders.set(path, result);
        return result;
    }
    /** Exact live tool ownership, including before a project has a Space binding.
     * Reuse the rollout reader without reserving turns or persisting unbound text. */
    async toolTurn(nativeSessionId: string, nativeTurnId: string): Promise<{ cwd: string; startedAt?: string } | undefined> {
        if (this.closed) return;
        const cwd = await this.sessionDirectory(nativeSessionId);
        if (!cwd || this.closed) return;
        const sources = [...this.headers.values()].filter(header => header.id === nativeSessionId);
        if (!sources.length || sources.some(header => header.sourceKind !== 'user' || header.cwd !== cwd)) return;
        const snapshots: CodexSnapshot[] = [];
        for (const header of sources) {
            try {
                const { snapshot } = await this.readToolSource(header.path);
                if (snapshot.nativeSessionId !== nativeSessionId || snapshot.cwd !== cwd
                    || snapshot.sourceKind !== 'user') return;
                // Match the persistent reader representation used by coversSource.
                snapshots.push(snapshot);
            } catch (error) { this.checkReadError(error); return; }
        }
        // A consistent historical prefix is not a competing current execution.
        // Require one source to prove coverage of every copy; divergent evidence
        // cannot authorize a tool merely because one file has the requested ID.
        let snapshot = snapshots.find(candidate => snapshots.every(prior => candidate === prior || coversSource(candidate, prior)));
        if (!snapshot) {
            try { snapshot = await paginatedToolSnapshot(sources, snapshots, this.progress); } catch (error) { this.checkReadError(error); return; }
        }
        const turn = snapshot?.turns.filter(item => item.sourceKind !== 'background').at(-1);
        if (turn?.nativeTurnId !== nativeTurnId || turn.status !== 'running' || turn.completedAt) return;
        return { cwd, startedAt: turn.startedAt };
    }
    async initializationStart(nativeSessionId: string, nativeTurnId?: string): Promise<string | undefined> {
        if (this.closed) return;
        await this.sessionDirectory(nativeSessionId);
        for (const source of this.headers.values()) {
            if (source.id !== nativeSessionId || source.sourceKind !== 'user') continue;
            let read: Awaited<ReturnType<typeof readCodexRollout>>;
            try { read = await this.readToolSource(source.path); }
            catch (error) { if (object(error).code === 'ENOENT') continue; throw error; }
            const { snapshot, state } = read;
            if (snapshot.nativeSessionId !== nativeSessionId || snapshot.cwd !== source.cwd) continue;
            const turn = nativeTurnId ? snapshot.turns.find(turn => turn.nativeTurnId === nativeTurnId || turn.rootTurnId === nativeTurnId)
                : snapshot.turns.findLast(turn => turn.status === 'running');
            const pending = state.parser.pending.filter(record => object(object(record.raw).payload).role === 'user')
                .map(record => recordTime(record.raw));
            const start = [turn?.startedAt, ...(turn?.records.map(record => record.message.chat_time) ?? pending)]
                .filter((time): time is string => typeof time === 'string' && Number.isFinite(Date.parse(time))).sort()[0];
            if (start) return start;
        }
    }
}
