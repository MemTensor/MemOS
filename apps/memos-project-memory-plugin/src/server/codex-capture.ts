import { readTrace } from '../storage/trace-content.ts';
import { Worker, isMainThread } from 'node:worker_threads';
import { setImmediate as yieldToIO } from 'node:timers/promises';
import { sanitizeCodexReceipt } from '../storage/sanitize-content.ts';
import { createHash, randomUUID } from 'node:crypto';
import { readdir, stat } from 'node:fs/promises';
import { homedir } from 'node:os';
import { dirname, isAbsolute, join, resolve } from 'node:path';
import { isDeepStrictEqual } from 'node:util';
import type { AgentEvent } from '../adapters/types.ts';
import { isoTime, object, textField } from '../adapters/_shared/transcript.ts';
import { currentBudget, throwIfExpired } from '../adapters/_shared/deadline.ts';
import { filterRecoveredReasoning, openRollout, parseCodexRollout, readCodexRollout } from '../adapters/codex-cli/rollout.ts';
import { codexReaderVersion, type CodexReaderState, type CodexSnapshot } from '../adapters/codex-cli/types.ts';
import type { Config } from '../config/config.ts';
import { readSessionTitles } from '../adapters/session-titles.ts';
import type { MemoryScope } from '../storage/memory-scopes.ts';
import type { Store } from '../storage/store.ts';

export interface CodexCaptureOptions { codexRoots?: string[] }
type SourceLookup = {lookup: 'directory' | 'turn' | 'initialization' | 'activation'; nativeSessionId: string; nativeTurnId?: string; paths?: string[]}
    | {lookup: 'titles'};
export type CodexReadRequest = {id: string; config?: Config} & ({capture: true; forceDiscovery: boolean} | SourceLookup);
type Page = { ordinal: number; owner: string; parentOffset?: number };
type Header = { page?: Page; path: string; id: string; cwd: string; parent?: string; agentPath?: string; sourceKind: CodexSnapshot['sourceKind'] };
type Source = { path: string; state?: string | null; nativeSessionId: string | null; error: string | null; updatedAt: string };
type Receipt = { id: string; event: string };
type ReceiptEvent = { receipt: Receipt; event: AgentEvent };
type SourceWrite = { path: string; state: CodexReaderState | null; error: string | null; checkpoint?: string | null; nativeSessionId?: string; updatedAt?: string };
type CapturePlan = ReturnType<typeof reconcileSources> & { rootGroups: string[][]; rootPaths: [string, string[]][]; events: ReceiptEvent[]; headers: Header[]; pending: [string, CodexReaderState][] };
type SourceRecovery = {
    admitted: boolean;
    state?: CodexReaderState;
    captured?: CodexSnapshot;
    reuseUnchanged: boolean;
    writeCheckpoint: boolean;
};
type SourceResult =
    | { kind: 'ignored' }
    | { kind: 'empty'; previouslySaved: boolean }
    | { kind: 'readable' | 'quarantined' | 'emptied'; snapshot: CodexSnapshot; update?: SourceWrite }
    | { kind: 'unavailable'; snapshot?: CodexSnapshot; update?: SourceWrite; retirementCandidate?: CodexSnapshot };

function withGap(snapshot: CodexSnapshot, gap: string): CodexSnapshot {
    const copy = structuredClone(snapshot);
    copy.gaps.push(gap);
    return copy;
}

function sourceError(path: string, state: CodexReaderState | undefined, saved: Source | undefined, error: string): SourceWrite | undefined {
    return saved?.error === error ? undefined : { path, state: state ?? null, error };
}
function quarantinedSource(path: string, state: CodexReaderState, saved: Source | undefined): SourceResult {
    return {
        kind: 'quarantined', snapshot: withGap(state.parser.snapshot, 'source_identity_changed'),
        update: sourceError(path, state, saved, `Codex 源身份发生变化，已隔离: ${path}`),
    };
}

const now = () => new Date().toISOString();

/** A matching session ID alone does not prove that an archive retained its history. */
function coversSource(replacement: CodexSnapshot, prior: CodexSnapshot): boolean {
    if (replacement.nativeSessionId !== prior.nativeSessionId || replacement.sourcePath === prior.sourcePath
        || replacement.gaps.length || replacement.turns.some(turn => turn.gaps.some(gap => gap !== 'expired_user'))) return false;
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
async function hasPageBoundary(path: string, offset: number, start: number, end: number): Promise<boolean> {
    const file = await openRollout(path);
    try {
        const info = await file.stat();
        if (!info.isFile() || info.size < offset) return false;
        const newline = Buffer.alloc(1);
        if ((await file.read(newline, 0, 1, offset - 1)).bytesRead !== 1 || newline[0] !== 10) return false;
        let ordinal = start;
        for await (const line of file.readLines({start: 0, end: offset - 1, autoClose: false})) {
            if (ordinal >= end || object(JSON.parse(line)).ordinal !== ordinal++) return false;
        }
        return ordinal === end;
    } finally { await file.close(); }
}

async function paginatedToolSnapshot(headers: Header[], snapshots: CodexSnapshot[]): Promise<CodexSnapshot | undefined> {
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
            if (await hasPageBoundary(candidate.path, page.parentOffset, candidate.ordinal, page.ordinal) !== (candidate === prev)) return;
        }
    }
    return pages.at(-1)!.snapshot;
}

function reconcileSources(results: SourceResult[]) {
    const readable = results.flatMap(result => result.kind === 'readable' ? [result.snapshot] : []);
    const retired = new Set<string>();
    for (const result of results) {
        if (result.kind !== 'unavailable' || !result.retirementCandidate) continue;
        const prior = result.retirementCandidate;
        if (readable.some(next => coversSource(next, prior))) retired.add(prior.sourcePath);
    }
    const retained = results.flatMap(result =>
        'snapshot' in result && result.snapshot && !retired.has(result.snapshot.sourcePath) ? [result.snapshot] : []);
    const updates = results.flatMap(result => 'update' in result && result.update ? [result.update] : []);
    const changedPaths = new Set(updates.map(update => update.path));
    const changed = updates.length > 0 || retired.size > 0 || results.some(result => result.kind === 'empty' && result.previouslySaved);
    return { retired, retained, updatedReaders: readable.filter(snapshot => changedPaths.has(snapshot.sourcePath)), updates, changed, changedSnapshots: retained.filter(snapshot => changedPaths.has(snapshot.sourcePath)) };
}

/** Metadata discovery never follows directory symlinks or reads task bodies. */
export async function sourceFiles(directory: string, depth = 4): Promise<string[]> {
    let entries;
    try { entries = await readdir(directory, { withFileTypes: true }); }
    catch (error) { if (object(error).code === 'ENOENT') return []; throw error; }
    const paths: string[] = [];
    for (const entry of entries) {
        if (entry.isFile() && /^rollout.*\.jsonl$/.test(entry.name)) paths.push(join(directory, entry.name));
        else if (entry.isDirectory() && depth > 0) paths.push(...await sourceFiles(join(directory, entry.name), depth - 1));
    }
    return paths.sort();
}

export async function sourceHeader(path: string): Promise<Header | undefined> {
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

/** Hooks, recovery and polling all feed the same persistent source readers. */
export class CodexCapture {
    private running: Promise<boolean> | undefined;
    private lastDiscovery = 0;
    private lastRead = 0;
    private headers = new Map<string, Header>();
    private pendingSources = new Map<string, CodexReaderState>();
    private closed = false;
    // Keep live identity lookups off the history planner's message queue.
    private readersByTask = new Map<'history' | 'lookup', Worker>();
    private stopping?: Promise<void>;
    private requests = new Map<string, { worker: Worker; resolve: (value: unknown) => void; reject: (error: Error) => void }>();
    private directories = new Map<string, {signature: string; paths: string[]; children: string[]}>();
    private headerStats = new Map<string, string>();
    private toolReaders = new Map<string, {state: CodexReaderState; snapshot: CodexSnapshot}>();
    private readers = new Map<string, {updatedAt: string; state: CodexReaderState; snapshot?: CodexSnapshot}>();
    readonly roots: string[];
    constructor(privateStore: Store, options: CodexCaptureOptions = {}) {
        this.store = privateStore;
        const home = process.env.CODEX_HOME || join(homedir(), '.codex');
        this.roots = options.codexRoots ?? [join(home, 'sessions'), join(home, 'archived_sessions')];
        if (isMainThread) this.store.db.exec(`CREATE TABLE IF NOT EXISTS codex_receipts(
            id TEXT PRIMARY KEY,event TEXT NOT NULL,status TEXT NOT NULL DEFAULT 'pending',createdAt TEXT NOT NULL,error TEXT);
            CREATE TABLE IF NOT EXISTS codex_sources(
            path TEXT PRIMARY KEY,state TEXT,nativeSessionId TEXT,error TEXT,updatedAt TEXT NOT NULL);`);
    }
    private store: Store;
    close() {
        this.closed = true; this.pendingSources.clear(); this.readers.clear(); this.toolReaders.clear();
        this.directories.clear(); this.headerStats.clear();
        return this.stopping ??= Promise.all([...this.readersByTask.values()].map(worker => worker.terminate())).then(() => {});
    }
    private read(forceDiscovery: boolean): Promise<CapturePlan | undefined> {
        return this.request<CapturePlan>({capture: true, forceDiscovery});
    }
    private request<T>(operation: {capture: true; forceDiscovery: boolean} | SourceLookup): Promise<T | undefined> {
        if (this.closed) return Promise.resolve(undefined);
        if (!this.store.db.location()) return ('capture' in operation ? this.plan(operation.forceDiscovery) : this.lookup(operation)) as Promise<T | undefined>;
        const task = 'capture' in operation ? 'history' : 'lookup';
        const worker = this.readersByTask.get(task) ?? this.startReader(task);
        const id = randomUUID();
        return new Promise((resolve, reject) => {
            this.requests.set(id, { worker, resolve: value => resolve(value as T | undefined), reject });
            try { worker.postMessage({...operation, id, config: this.store.config?.value} satisfies CodexReadRequest); }
            catch (error) { this.requests.delete(id); reject(error); }
        });
    }
    private startReader(task: 'history' | 'lookup') {
        const worker = new Worker(new URL('./history-reader.ts', import.meta.url), {
            workerData: {path: this.store.db.location(), options: {codexRoots: this.roots, home: this.store.home}},
        });
        worker.on('message', (reply: {id: string; result?: unknown; headers?: Header[]; error?: string}) => {
            const request = this.requests.get(reply.id);
            if (!request) return;
            this.requests.delete(reply.id);
            if (this.closed) return request.resolve(undefined);
            if (reply.error) return request.reject(new Error(reply.error));
            if (reply.headers) this.headers = new Map(reply.headers.map(header => [header.path, header]));
            request.resolve(reply.result);
        });
        let failure: Error | undefined;
        worker.once('error', error => { failure = error instanceof Error ? error : new Error(String(error)); });
        worker.once('exit', () => {
            this.readersByTask.delete(task);
            for (const [id, request] of this.requests) {
                if (request.worker !== worker) continue;
                this.requests.delete(id);
                if (this.closed) request.resolve(undefined);
                else request.reject(failure ?? new Error('Codex 读取线程已停止'));
            }
        });
        this.readersByTask.set(task, worker);
        return worker;
    }
    get sourceHeaders() { return [...this.headers.values()]; }
    /** Read-only identity checks share the capture reader and never transfer task bodies. */
    async lookup(request: SourceLookup): Promise<unknown> {
        if (request.lookup === 'titles') return readSessionTitles('codex-cli', this.roots[0] ? dirname(this.roots[0]) : undefined);
        if (request.lookup === 'turn') return this.toolTurn(request.nativeSessionId, request.nativeTurnId ?? '');
        if (request.lookup === 'initialization') return this.initializationStart(request.nativeSessionId, request.nativeTurnId);
        if (request.lookup === 'activation') await this.refreshHeaders(request.paths ?? []);
        const cwd = await this.sessionDirectory(request.nativeSessionId);
        return request.lookup === 'directory' ? cwd : !!cwd && !!this.scopeFor(request.nativeSessionId);
    }
    async titles() {
        return this.request<Map<string, {title: string; titleRevision: number}>>({lookup: 'titles'});
    }
    /** Directory fingerprints detect new mirrors and pages without reopening every
     * rollout header. Only changed directories need another entry listing. */
    private async discoveredFiles(directory: string, depth = 4): Promise<string[]> {
        try {
            const info = await stat(directory), signature = `${info.dev}:${info.ino}:${info.mtimeMs}`;
            let saved = this.directories.get(directory);
            if (saved?.signature !== signature) {
                const entries = await readdir(directory, {withFileTypes: true});
                saved = {signature,
                    paths: entries.filter(entry => entry.isFile() && /^rollout.*\.jsonl$/.test(entry.name)).map(entry => join(directory, entry.name)),
                    children: depth > 0 ? entries.filter(entry => entry.isDirectory()).map(entry => join(directory, entry.name)) : []};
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
    private async refreshHeaders(paths: Iterable<string>, forceDiscovery = false) {
        const selected = new Set(paths);
        const discover = forceDiscovery || Date.now() - this.lastDiscovery >= 10_000;
        if (discover) {
            this.directories.clear(); this.headerStats.clear(); this.lastDiscovery = Date.now();
        }
        for (const root of this.roots) for (const path of await this.discoveredFiles(root)) {
            if (discover || !this.headers.has(path)) selected.add(path);
        }
        for (const path of selected) {
            if (this.closed) return;
            try {
                const info = await stat(path), signature = `${info.dev}:${info.ino}:${info.size}:${info.mtimeMs}:${info.ctimeMs}`;
                if (this.headerStats.get(path) === signature && this.headers.has(path)) continue;
                const header = info.isFile() ? await sourceHeader(path) : undefined;
                if (header) { this.headers.set(path, header); this.headerStats.set(path, signature); }
                else { this.headers.delete(path); this.headerStats.delete(path); }
            } catch { this.headers.delete(path); this.headerStats.delete(path); }
        }
    }
    enqueue(event: AgentEvent): string {
        if (!this.scopeFor(event.nativeSessionId)) return '';
        const serialized = JSON.stringify(sanitizeCodexReceipt(event));
        const id = createHash('sha256').update(serialized).digest('hex');
        this.store.db.prepare('INSERT OR IGNORE INTO codex_receipts(id,event,createdAt) VALUES(?,?,?)').run(id, serialized, now());
        return id;
    }
    private hasNewReceipt() {
        // Unresolved notices still participate in every regular poll. Only a first
        // attempt needs to bypass the interval or trigger a second concurrent pass.
        return !!this.store.row("SELECT 1 FROM codex_receipts WHERE status='pending' AND error IS NULL LIMIT 1");
    }
    async flush(forceDiscovery = false): Promise<boolean> {
        if (this.closed) return false;
        if (!this.store.memory.captureStart('codex-cli')) {
            this.pendingSources.clear(); return false;
        }
        while (this.running) {
            const changed = await this.running;
            if (this.closed || !forceDiscovery && !this.hasNewReceipt()) return changed;
        }
        if (!forceDiscovery && Date.now() - this.lastRead < 2_000 && !this.hasNewReceipt()) return false;
        const work = (async () => {
            // Recheck the installation and retention generation before committing.
            const admission = this.admission();
            const plan = await this.read(forceDiscovery);
            if (!plan || this.closed || admission !== this.admission()) return false;
            this.headers = new Map(plan.headers.map(header => [header.path, header]));
            this.pendingSources = new Map(plan.pending);
            if (plan.changed || plan.events.length) await this.commitSources(plan, admission);
            return plan.rootGroups.length > 0;
        })();
        this.running = work;
        try { const changed = await work; this.lastRead = Date.now(); return changed; }
        finally { if (this.running === work) this.running = undefined; }
    }
    private admission() {
        return JSON.stringify([this.store.memory.captureStart('codex-cli'),
            this.store.codexExpiryRevision]);
    }
    /** Read-only planning also runs in the existing history reader Worker. */
    async plan(forceDiscovery: boolean): Promise<CapturePlan | undefined> {
        const receipts = this.store.rows("SELECT id,event FROM codex_receipts WHERE status='pending' ORDER BY createdAt,id") as unknown as Receipt[];
        const events = receipts.map(receipt => ({ receipt, event: JSON.parse(receipt.event) as AgentEvent }));
        const previous = new Map((this.store.rows('SELECT path,nativeSessionId,error,updatedAt FROM codex_sources') as unknown as Source[]).map(source => [source.path, source]));
        if (!this.store.memory.captureStart('codex-cli')) { this.pendingSources.clear(); return; }
        const selected = await this.selectSources(previous, events, forceDiscovery);
        const results: SourceResult[] = [];
        const before = new Map<string, CodexSnapshot>();
        for (const path of [...selected].sort()) {
            if (this.closed) return;
            const saved = previous.get(path);
            const recovery = this.recoverSource(path, saved);
            const prior = recovery.state?.parser.snapshot ?? recovery.captured;
            if (prior) before.set(path, prior);
            try {
                if (!recovery.admitted) {
                    results.push(recovery.state ? quarantinedSource(path, recovery.state, saved) : { kind: 'ignored' });
                    continue;
                }
                const cached = this.readers.get(path);
                const read = await readCodexRollout(path, recovery.state,
                    recovery.reuseUnchanged && cached?.state === recovery.state ? cached?.snapshot : undefined);
                if (this.closed) return;
                const result = this.acceptRead(path, saved, recovery, read);
                results.push(result);
                if (result.kind === 'readable') this.readers.set(path, {updatedAt: saved?.updatedAt ?? '', state: read.state, snapshot: result.snapshot});
            } catch (error) {
                if (this.closed) return;
                results.push(this.unavailableSource(path, saved, recovery.state, error));
            }
        }
        if (this.closed) return;
        const plan = reconcileSources(results);
        const rootIds = new Set<string>();
        const rootPaths = new Map<string, Set<string>>();
        const relatedRoots = new Map<string, Set<string>>();
        for (const snapshot of plan.changedSnapshots) {
            const prior = before.get(snapshot.sourcePath);
            const changedRoots = new Set<string>();
            const oldTurns = new Map(prior?.turns.map(turn => [turn.nativeTurnId, turn]) ?? []);
            const {turns: _old, ...oldMeta} = prior ?? snapshot;
            const {turns: _next, ...nextMeta} = snapshot;
            // Derived source gaps (partial lines and pending attribution) are absent
            // from parser checkpoints. Compare their persisted projection as well.
            const persisted = this.store.row('SELECT gaps FROM codex_source_meta WHERE sourcePath=?', snapshot.sourcePath);
            const metadataChanged = !!previous.get(snapshot.sourcePath)?.error || JSON.stringify(oldMeta) !== JSON.stringify(nextMeta)
                || persisted?.gaps !== JSON.stringify(snapshot.gaps);
            for (const turn of snapshot.turns) {
                const old = oldTurns.get(turn.nativeTurnId);
                // Persisted checkpoints omit undefined fields. Keep JSON equality as the fallback.
                if (metadataChanged || !old || (!isDeepStrictEqual(old, turn) && JSON.stringify(old) !== JSON.stringify(turn))) {
                    changedRoots.add(turn.rootTurnId); if (old) changedRoots.add(old.rootTurnId);
                    if (old && old.rootTurnId !== turn.rootTurnId) {
                        const group = new Set([...(relatedRoots.get(old.rootTurnId) ?? [old.rootTurnId]),
                            ...(relatedRoots.get(turn.rootTurnId) ?? [turn.rootTurnId])]);
                        for (const root of group) relatedRoots.set(root, group);
                    }
                }
                oldTurns.delete(turn.nativeTurnId);
            }
            for (const turn of oldTurns.values()) changedRoots.add(turn.rootTurnId);
            for (const root of changedRoots) {
                rootIds.add(root);
                const paths = rootPaths.get(root) ?? new Set<string>(); paths.add(snapshot.sourcePath); rootPaths.set(root, paths);
            }
        }
        for (const path of plan.retired) for (const turn of before.get(path)?.turns ?? []) rootIds.add(turn.rootTurnId);
        // Compare complete source evidence in the Worker; transfer only changed rounds.
        plan.changedSnapshots = plan.changedSnapshots.map(snapshot => ({...snapshot, turns: snapshot.turns.filter(turn => rootIds.has(turn.rootTurnId))}));
        plan.updates = plan.updates.filter(update => !plan.retired.has(update.path));
        for (const path of plan.retired) { this.headers.delete(path); this.headerStats.delete(path); this.readers.delete(path); this.toolReaders.delete(path); this.pendingSources.delete(path); }
        for (const update of plan.updates) {
            this.pendingSources.delete(update.path);
            if (update.state) {
                update.nativeSessionId = update.state.parser.snapshot.nativeSessionId;
                update.checkpoint = this.store.codex.checkpoint(update.state);
                update.updatedAt = now();
                this.readers.set(update.path, {updatedAt: update.updatedAt, state: update.state, snapshot: this.readers.get(update.path)?.snapshot});
            } else update.checkpoint = null;
            update.state = null;
        }
        plan.updatedReaders = plan.updatedReaders.map(snapshot => ({...snapshot, turns: []}));
        plan.retained = plan.retained.filter(snapshot => events.some(({event}) => event.nativeSessionId === snapshot.nativeSessionId)).map(snapshot => ({...snapshot, turns: snapshot.turns.map(turn => ({...turn, records: []}))}));
        this.lastRead = Date.now();
        return {...plan, rootGroups: [...new Set([...rootIds].map(root => relatedRoots.get(root) ?? new Set([root])))].map(group => [...group]), rootPaths: [...rootPaths].map(([root, paths]) => [root, [...paths]]), events, headers: [...this.headers.values()], pending: [...this.pendingSources].map(([path, state]) => [path, {...state, parser: {...state.parser, pending: [], snapshot: {...state.parser.snapshot, turns: []}}}])};
    }
    private async selectSources(previous: Map<string, Source>, events: ReceiptEvent[], forceDiscovery: boolean) {
        const selected = new Set<string>();
        const explicit = new Set<string>();
        for (const { event } of events) {
            const raw = object(event.raw);
            const main = textField(raw, 'transcript_path', 'transcriptPath');
            if (main && isAbsolute(main)) explicit.add(resolve(main));
            const child = textField(raw, 'agent_transcript_path');
            if (child && isAbsolute(child)) explicit.add(resolve(child));
        }
        const paths = new Set([...previous.keys(), ...explicit, ...this.pendingSources.keys()]);
        await this.refreshHeaders(paths, forceDiscovery);
        for (const [path, saved] of previous) {
            if (this.closed) return selected;
            if (this.headers.has(path)) continue;
            try { await stat(path); }
            catch (error) {
                // A verified missing original may have moved while the service was stopped.
                // Never use its saved identity to admit a readable replacement.
                if (object(error).code !== 'ENOENT') continue;
                const body = this.store.row('SELECT state FROM codex_sources WHERE path=?', path)?.state;
                const state = body ? JSON.parse(String(body)) as CodexReaderState : undefined;
                if (state?.version === codexReaderVersion) {
                    this.readers.set(path, {updatedAt: saved.updatedAt, state});
                    const source = state.parser.snapshot;
                    this.headers.set(path, {path, id: source.nativeSessionId, cwd: source.cwd, parent: source.parentNativeSessionId, agentPath: source.agentPath, sourceKind: source.sourceKind});
                }
            }
        }
        // This cache lives only for the synchronous header pass. Recheck each source before I/O.
        const bySession = new Map<string, MemoryScope | undefined>();
        for (const header of this.headers.values()) if (this.scopeFor(header.id, bySession)) selected.add(header.path);
        // A replaced path must be quarantined using its header alone. Never read
        // a replacement body just because this path used to belong to a bound project.
        for (const [path, source] of previous) {
            const nativeSessionId = source.nativeSessionId ?? (source.state ? (JSON.parse(source.state) as CodexReaderState).parser.snapshot.nativeSessionId : '');
            const session = this.store.row("SELECT id FROM sessions WHERE agentType='codex-cli' AND nativeSessionId=?", nativeSessionId);
            if (session && this.store.memory.localSession(this.store.session(String(session.id))!)) selected.add(path);
        }
        for (const path of this.pendingSources.keys()) if (!selected.has(path)) this.pendingSources.delete(path);
        return selected;
    }
    private recoverSource(path: string, saved: Source | undefined): SourceRecovery {
        const cached = this.readers.get(path);
        if (saved && cached?.updatedAt !== saved.updatedAt) {
            // Fetch a body only for this source when its persisted checkpoint changes.
            saved.state = this.store.row('SELECT state FROM codex_sources WHERE path=?', path)?.state as string | null;
        }
        const checkpoint = saved ? cached?.updatedAt === saved.updatedAt ? cached.state
            : saved.state ? JSON.parse(saved.state) as CodexReaderState : undefined : this.pendingSources.get(path);
        if (saved && checkpoint && checkpoint !== cached?.state) this.readers.set(path, {updatedAt: saved.updatedAt, state: checkpoint});
        const state = checkpoint?.version === codexReaderVersion ? checkpoint : undefined;
        const scope = this.scopeFor(this.headers.get(path)?.id ?? '');
        const rebound = !!saved && !!scope && (!!scope.enabledAt && scope.enabledAt > saved.updatedAt);
        const recover = !!saved?.error || !state || rebound;
        const captured = recover ? this.capturedSnapshot(path) : undefined;
        let restored = false;
        if (state && captured) {
            const turns = new Map(state.parser.snapshot.turns.map(turn => [turn.nativeTurnId, turn]));
            for (const turn of captured.turns) {
                const prior = turns.get(turn.nativeTurnId), ids = new Set(prior?.records.map(record => record.sourceId) ?? []);
                if (turn.records.some(record => !ids.has(record.sourceId))) { turns.set(turn.nativeTurnId, turn); restored = true; }
            }
            if (restored) state.parser.snapshot.turns = [...turns.values()];
        }
        if (state && (restored || state !== cached?.state)) filterRecoveredReasoning(state.parser);
        return { state, captured, admitted: !!scope, reuseUnchanged: !!saved && !recover,
            writeCheckpoint: restored || !saved || !!saved.error || rebound };
    }
    private acceptRead(path: string, saved: Source | undefined, recovery: SourceRecovery,
        read: Awaited<ReturnType<typeof readCodexRollout>>): SourceResult {
        const { state, captured } = recovery;
        if (!read.changed && recovery.reuseUnchanged) {
            // This installation has already admitted these records. Retain
            // the snapshot for archive and receipt checks without rewriting it.
            read.snapshot.turns = read.snapshot.turns.filter(turn => turn.records.length);
            const gaps = this.store.row('SELECT gaps FROM codex_source_meta WHERE sourcePath=?', path)?.gaps;
            return { kind: 'readable', snapshot: read.snapshot,
                ...(gaps !== JSON.stringify(read.snapshot.gaps) ? {update: {path, state: read.state, error: null}} : {}) };
        }
        const readScope = this.scopeFor(read.snapshot.nativeSessionId);
        if (!readScope) return { kind: 'ignored' };
        // Resolve after the asynchronous read and reuse only for this synchronous filter.
        const allows = (time?: string) => {
            const timestamp = isoTime(time);
            return !!readScope.enabledAt && (!timestamp || readScope.enabledAt <= timestamp);
        };
        this.filter(read.snapshot, allows, false, captured ?? state?.parser.snapshot);
        this.filter(read.state.parser.snapshot, allows, true, captured ?? state?.parser.snapshot);
        read.state.parser.pending = read.state.parser.pending.filter(item => allows(this.store.memory.recordTime(item.raw)));
        const prior = state?.parser.snapshot;
        if (state && prior && (read.snapshot.nativeSessionId !== prior.nativeSessionId || read.snapshot.cwd !== prior.cwd || read.snapshot.parentNativeSessionId !== prior.parentNativeSessionId)) {
            return quarantinedSource(path, state, saved);
        }
        if (!read.snapshot.turns.some(turn => turn.records.length)) {
            if (prior?.turns.some(turn => turn.records.length)) {
                return { kind: 'emptied', snapshot: withGap(prior, `source_empty_after_capture:${path}`),
                    update: sourceError(path, state, saved, `Codex 原有轨迹已变为空源，保留已有记录: ${path}`) };
            }
            // Keep the reader in memory until a user submission populates the file.
            this.pendingSources.set(path, read.state);
            return { kind: 'empty', previouslySaved: !!saved };
        }
        const update = read.changed || recovery.writeCheckpoint
            ? { path, state: read.state, error: null } : undefined;
        return { kind: 'readable', snapshot: read.snapshot, update };
    }
    private unavailableSource(path: string, saved: Source | undefined, state: CodexReaderState | undefined, error: unknown): SourceResult {
        const code = object(error).code;
        if (!saved && state && !state.parser.snapshot.turns.some(turn => turn.records.length) && code === 'ENOENT') {
            this.pendingSources.delete(path);
            this.headers.delete(path);
            return { kind: 'ignored' };
        }
        const message = `Codex 源暂不可读: ${path} (${String(code ?? 'read_error')})`;
        // Unread bytes and unattributed events prevent proving archive coverage.
        const retirementCandidate = code === 'ENOENT' && state && state.byteOffset === state.observedSize && !state.parser.pending.length
            ? state.parser.snapshot : undefined;
        return { kind: 'unavailable', snapshot: state && withGap(state.parser.snapshot, `source_unavailable:${path}`),
            retirementCandidate, update: sourceError(path, state, saved, message) };
    }
    private async commitSources(plan: CapturePlan, admission: string) {
        const liveScopes = new Map<string, string>();
        for (const snapshot of plan.changedSnapshots) {
            const scope = this.scopeFor(snapshot.nativeSessionId);
            if (scope && snapshot.turns.some(turn => turn.records.length)) {
                const local = this.scopeFor(snapshot.nativeSessionId, undefined, true);
                if (local) liveScopes.set(snapshot.sourcePath, local.id);
            }
        }
        const rootPaths = new Map(plan.rootPaths);
        for (const roots of plan.rootGroups) {
            if (this.closed || admission !== this.admission()) return;
            this.store.requireCaptureSpace();
            this.store.db.exec('BEGIN');
            try {
                for (const path of plan.retired) {
                    this.store.db.prepare('DELETE FROM codex_source_meta WHERE sourcePath=?').run(path);
                    this.store.db.prepare('DELETE FROM codex_execution_sources WHERE sourcePath=? AND rootTurnId IN (SELECT value FROM json_each(?))').run(path, JSON.stringify(roots));
                    this.store.db.prepare('DELETE FROM codex_event_sources WHERE sourcePath=? AND sourceId IN (SELECT sourceId FROM codex_event_meta WHERE rootTurnId IN (SELECT value FROM json_each(?)))').run(path, JSON.stringify(roots));
                }
                const snapshots = plan.changedSnapshots.filter(snapshot => roots.some(root => rootPaths.get(root)?.includes(snapshot.sourcePath))).map(snapshot => ({...snapshot, turns: snapshot.turns.filter(turn => roots.includes(turn.rootTurnId))}));
                const result = this.store.codex.apply(snapshots, {rootIds: roots, requireBinding: true, liveScopes});
                this.store.prepareCodexUploads(true, result.rootIds);
                this.store.db.exec('COMMIT');
            } catch (error) { this.store.db.exec('ROLLBACK'); throw error; }
            await yieldToIO();
        }
        for (const update of plan.updates) {
            if (this.closed || admission !== this.admission()) return;
            this.store.requireCaptureSpace();
            this.store.db.prepare(`INSERT INTO codex_sources(path,state,nativeSessionId,error,updatedAt) VALUES(?,?,?,?,?)
                ON CONFLICT(path) DO UPDATE SET state=excluded.state,nativeSessionId=excluded.nativeSessionId,error=excluded.error,updatedAt=excluded.updatedAt`)
                .run(update.path, update.checkpoint ?? null, update.nativeSessionId ?? null, update.error, update.updatedAt ?? now());
            if (update.error) this.store.diagnostic(update.error);
            await yieldToIO();
        }
        if (this.closed || admission !== this.admission()) return;
        this.store.db.exec('BEGIN');
        try {
            for (const path of plan.retired) {
                this.store.db.prepare('DELETE FROM codex_source_meta WHERE sourcePath=?').run(path);
                this.store.db.prepare('DELETE FROM codex_sources WHERE path=?').run(path);
                this.headers.delete(path);
            }
            for (const { receipt, event } of plan.events) {
                const empty = [...this.pendingSources.values()].some(state => state.parser.snapshot.nativeSessionId === event.nativeSessionId);
                if (empty && event.event !== 'turn-start') {
                    this.store.db.prepare('DELETE FROM codex_receipts WHERE id=?').run(receipt.id);
                    continue;
                }
                const sources = plan.retained.filter(snapshot => snapshot.nativeSessionId === event.nativeSessionId);
                const found = sources.find(snapshot => snapshot.sourceKind !== 'unknown');
                const resolved = found?.sourceKind === 'background' || !!found && (!event.nativeTurnId || sources.some(snapshot => snapshot.turns.some(turn => turn.nativeTurnId === event.nativeTurnId)));
                this.store.db.prepare('UPDATE codex_receipts SET status=?,error=? WHERE id=?').run(resolved ? found!.sourceKind === 'background' ? 'filtered' : 'processed' : 'pending', resolved ? null : '等待原始会话和对应执行轮落盘', receipt.id);
            }
            this.store.db.exec('COMMIT');
            for (const update of plan.updates) this.pendingSources.delete(update.path);
        } catch (error) { this.store.db.exec('ROLLBACK'); throw error; }
    }
    private scopeFor(nativeSessionId: string, bySession?: Map<string, MemoryScope | undefined>, create = false) {
        const seen = new Set<string>();
        let id: string | undefined = nativeSessionId;
        while (id && !seen.has(id)) {
            seen.add(id);
            const header = [...this.headers.values()].find(candidate => candidate.id === id);
            if (!header) return undefined;
            if (header.sourceKind === 'user') {
                if (bySession?.has(header.id)) return bySession.get(header.id);
                const scope = this.store.memory.local('codex-cli', header.cwd, create, header.id);
                bySession?.set(header.id, scope);
                return scope;
            }
            if (header.sourceKind !== 'subagent') return undefined;
            id = header.parent;
        }
        return undefined;
    }
    /** The original session header, rather than a tool's cwd, controls activation. */
    async sessionDirectory(nativeSessionId: string): Promise<string | undefined> {
        if (this.closed) return;
        if (isMainThread && this.store.db.location()) return this.request<string>({lookup: 'directory', nativeSessionId});
        const paths: string[] = [], ancestors = new Set<string>();
        let ancestor: string | undefined = nativeSessionId;
        while (ancestor && !ancestors.has(ancestor)) {
            ancestors.add(ancestor);
            const known = [...this.headers.values()].filter(header => header.id === ancestor);
            paths.push(...known.map(header => header.path));
            ancestor = known[0]?.parent;
        }
        await this.refreshHeaders(paths);
        const headers = [...this.headers.values()];
        const seen = new Set<string>();
        let id: string | undefined = nativeSessionId;
        while (id && !seen.has(id)) {
            seen.add(id);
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
        const read = await readCodexRollout(path, prior?.state, prior?.snapshot);
        const snapshot = read.changed || !prior ? JSON.parse(JSON.stringify(read.snapshot)) as CodexSnapshot : prior.snapshot;
        const result = {...read, snapshot};
        this.toolReaders.set(path, result);
        return result;
    }
    /** Exact live tool ownership, including before a project has a Space binding.
     * Reuse the rollout reader without reserving turns or persisting unbound text. */
    async toolTurn(nativeSessionId: string, nativeTurnId: string): Promise<{ cwd: string; startedAt?: string } | undefined> {
        if (this.closed) return;
        if (isMainThread && this.store.db.location()) return this.request<{cwd: string; startedAt?: string}>({lookup: 'turn', nativeSessionId, nativeTurnId});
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
            } catch { return; }
        }
        // A consistent historical prefix is not a competing current execution.
        // Require one source to prove coverage of every copy; divergent evidence
        // cannot authorize a tool merely because one file has the requested ID.
        let snapshot = snapshots.find(candidate => snapshots.every(prior => candidate === prior || coversSource(candidate, prior)));
        if (!snapshot) {
            try { snapshot = await paginatedToolSnapshot(sources, snapshots); } catch { return; }
        }
        const turn = snapshot?.turns.filter(item => item.sourceKind !== 'background').at(-1);
        if (turn?.nativeTurnId !== nativeTurnId || turn.status !== 'running' || turn.completedAt) return;
        return { cwd, startedAt: turn.startedAt };
    }
    async initializationStart(nativeSessionId: string, nativeTurnId?: string): Promise<string | undefined> {
        if (this.closed) return;
        if (isMainThread && this.store.db.location()) return this.request<string>({lookup: 'initialization', nativeSessionId, nativeTurnId});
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
                .map(record => this.store.memory.recordTime(record.raw));
            const start = [turn?.startedAt, ...(turn?.records.map(record => record.message.chat_time) ?? pending)]
                .filter((time): time is string => typeof time === 'string' && Number.isFinite(Date.parse(time))).sort()[0];
            if (start) return start;
        }
    }
    async activation(input: { agentType: string; cwd: string; nativeSessionId?: string; parentNativeSessionId?: string; raw?: unknown }): Promise<boolean> {
        if (this.closed || !input.nativeSessionId) return false;
        const raw = object(input.raw);
        const paths = [textField(raw, 'transcript_path', 'transcriptPath'), textField(raw, 'agent_transcript_path')]
            .filter((path): path is string => !!path && isAbsolute(path));
        if (isMainThread && this.store.db.location()) {
            const active = await this.request<boolean>({lookup: 'activation', nativeSessionId: input.nativeSessionId, paths});
            return !!active && !this.closed && !!this.scopeFor(input.nativeSessionId);
        }
        await this.refreshHeaders(paths);
        return !!await this.sessionDirectory(input.nativeSessionId) && !!this.scopeFor(input.nativeSessionId);
    }
    /** Canonical source associations survive reader-cache upgrades and binding changes. */
    private capturedSnapshot(path: string): CodexSnapshot | undefined {
        const source = this.store.row('SELECT * FROM codex_source_meta WHERE sourcePath=?', path);
        if (!source) return undefined;
        const turns = this.store.rows('SELECT * FROM codex_execution_sources WHERE sourcePath=?', path).map(turn => ({
            nativeTurnId: String(turn.nativeTurnId), rootTurnId: String(turn.rootTurnId), parentTurnId: turn.parentTurnId == null ? undefined : String(turn.parentTurnId),
            startedAt: turn.startedAt == null ? undefined : String(turn.startedAt), completedAt: turn.completedAt == null ? undefined : String(turn.completedAt),
            status: turn.status as CodexSnapshot['turns'][number]['status'], expectedChildren: JSON.parse(String(turn.expectedChildren)), gaps: JSON.parse(String(turn.gaps)),
            records: [] as CodexSnapshot['turns'][number]['records'],
        }));
        const byTurn = new Map(turns.map(turn => [turn.nativeTurnId, turn]));
        for (const record of this.store.rows(`SELECT m.*,t.raw,t.message FROM codex_event_sources s JOIN codex_event_meta m ON m.sourceId=s.sourceId JOIN traces t ON t.id=m.traceId LEFT JOIN internal_id_values identity ON identity.kind='source' AND identity.key=m.sourceId WHERE s.sourcePath=? ORDER BY m.sourceOrdinal,coalesce(identity.originalValue,m.sourceId)`, path)) {
            const sourceId = JSON.parse(this.store.nativeSourceId(String(record.sourceId))) as [string, string];
            byTurn.get(String(record.nativeTurnId))?.records.push({ sourceId: sourceId[1], ...readTrace(record),
                nativeTurnId: String(record.nativeTurnId), originSessionId: String(record.originSessionId), sourceOrdinal: Number(record.sourceOrdinal),
                rootTurnId: String(record.rootTurnId), agentPath: record.agentPath == null ? undefined : String(record.agentPath) });
        }
        return { sourcePath: path, nativeSessionId: String(source.nativeSessionId), cwd: String(source.cwd), sourceKind: source.sourceKind as CodexSnapshot['sourceKind'],
            parentNativeSessionId: source.parentNativeSessionId == null ? undefined : String(source.parentNativeSessionId), agentPath: source.agentPath == null ? undefined : String(source.agentPath),
            startedAt: source.startedAt == null ? undefined : String(source.startedAt), gaps: JSON.parse(String(source.gaps)), turns };
    }
    private filter(snapshot: CodexSnapshot, allows: (time?: string) => boolean, retainBoundaries = false, previous?: CodexSnapshot) {
        const prior = new Map(previous?.turns.map(turn => [turn.nativeTurnId, turn]) ?? []);
        snapshot.turns = snapshot.turns.flatMap(turn => {
            const saved = prior.get(turn.nativeTurnId), captured = new Map(saved?.records.map(record => [record.sourceId, record]) ?? []);
            // Preserve earlier local evidence across a fresh installation.
            // Only IDs still present in the verified source can retain their association.
            const records = turn.records.flatMap(record => allows(record.message.chat_time ?? turn.startedAt ?? snapshot.startedAt) ? [record] : captured.has(record.sourceId) ? [captured.get(record.sourceId)!] : []);
            if (!records.length && !retainBoundaries) return [];
            if (saved && records.length && !records.some(record => allows(record.message.chat_time))) return [{ ...saved, records }];
            const boundary = records.length < turn.records.length || !allows(turn.startedAt);
            return [{ ...turn, records,
                expectedChildren: turn.expectedChildren.filter(child => allows(child.dispatchedAt) || saved?.expectedChildren.some(prior => prior.callId === child.callId)),
                gaps: boundary ? [...new Set([...turn.gaps, 'binding_boundary'])] : turn.gaps }];
        });
    }
    async context(event: AgentEvent, deadlineAt = event.deadlineAt ?? currentBudget().deadlineAt) {
        const expired = () => { try { throwIfExpired(deadlineAt); return false; } catch { return true; } };
        if (expired()) { this.enqueue(event); return undefined; }
        if (!await this.activation(event) || this.closed) return undefined;
        this.enqueue(event);
        if (expired()) return undefined;
        // The background poll consumes the receipt. A prompt only needs the verified
        // session header and turn ID, even when the rollout body has not landed yet.
        if (event.event !== 'turn-start') await this.flush();
        if (this.closed || expired()) return undefined;
        // A submission can precede its rollout record. Without the host's turn
        // identity, the latest readable turn may still belong to the preceding
        // input; capture the notification above, but never borrow that context.
        if (event.event === 'turn-start' && !event.nativeTurnId?.trim()) return undefined;
        const known = this.store.contextForCodex(event.nativeSessionId, event.nativeTurnId);
        if (known) return event.event !== 'turn-start'
            || this.store.session(known.sessionId)?.currentTurnId === known.conversationId ? known : undefined;
        if (event.event === 'turn-start' && event.nativeTurnId) {
            const raw = object(event.raw), attribution = object(raw.turn_attribution);
            const header = [...this.headers.values()].find(item => item.id === event.nativeSessionId);
            if (header?.sourceKind !== 'user') return undefined;
            return this.store.reserveCodexContext(event.nativeSessionId, event.nativeTurnId,
                textField(raw, 'root_turn_id') ?? textField(attribution, 'root_turn_id'),
                { nativeSessionId: header.id, cwd: header.cwd, sourceKind: header.sourceKind });
        }
        return undefined;
    }
}
