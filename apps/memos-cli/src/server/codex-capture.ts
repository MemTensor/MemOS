import { omitCodexPrefix, rememberCodexPrefix, sourceCutoff } from '../storage/source-retention.ts';
import { CodexSources, archivedRollout, coversSource, type Header } from './codex-source.ts';
export { sourceHeader } from './codex-source.ts';
import { normalizeTaskTrace } from '../adapters/_shared/task-trace.ts';
import { isTraceControl } from '../adapters/_shared/bind-records.ts';
import { readTrace } from '../storage/trace-content.ts';
import { Worker, isMainThread } from 'node:worker_threads';
import { setImmediate as yieldToIO, setTimeout as delay } from 'node:timers/promises';
import { sanitizeCodexReceipt } from '../storage/sanitize-content.ts';
import { createHash, randomUUID } from 'node:crypto';
import { readdir, stat } from 'node:fs/promises';
import { homedir } from 'node:os';
import { dirname, isAbsolute, join, resolve } from 'node:path';
import { isDeepStrictEqual } from 'node:util';
import type { AgentEvent } from '../adapters/types.ts';
import { isoTime, object, textField } from '../adapters/_shared/transcript.ts';
import { currentBudget, throwIfExpired } from '../adapters/_shared/deadline.ts';
import { filterRecoveredReasoning, readCodexRollout, restoreCodexReader } from '../adapters/codex-cli/rollout.ts';
import type { CodexReaderState, CodexSnapshot, CodexTurn } from '../adapters/codex-cli/types.ts';
import type { Config } from '../config/config.ts';
import { readSessionTitles } from '../adapters/session-titles.ts';
import type { MemoryScope } from '../storage/memory-scopes.ts';
import type { Store } from '../storage/store.ts';

export interface CodexCaptureOptions { codexRoots?: string[] }
type SourceLookup = {lookup: 'directory' | 'turn' | 'initialization' | 'activation'; nativeSessionId: string; nativeTurnId?: string; paths?: string[]}
    | {lookup: 'titles'};
// Start a discovery, resume its remaining paths, or check for changes between batches.
type Scan = { remaining?: string[]; pending?: string[] };
type CaptureRead = {capture: true; forceDiscovery: boolean; scan?: Scan};
export type CodexReadRequest = {id: string; config?: Config} & (CaptureRead | SourceLookup);
type Source = { path: string; state?: string | null; nativeSessionId: string | null; error: string | null; updatedAt: string };
type Receipt = { id: string; event: string; error: string | null };
type ReceiptEvent = { receipt: Receipt; event: AgentEvent; childId?: string };
type SourceWrite = { path: string; state: CodexReaderState | null; error: string | null; checkpoint?: string | null; nativeSessionId?: string; updatedAt?: string; activityAt?: string };
type CapturePlan = ReturnType<typeof reconcileSources> & { remaining?: string[]; repaired: Set<string>; rootGroups: string[][]; rootPaths: [string, string[]][]; events: ReceiptEvent[]; headers: Header[]; pending: [string, CodexReaderState][] };
type SourceRecovery = {
    admitted: boolean;
    state?: CodexReaderState;
    captured?: CodexSnapshot;
    replay: boolean;
    reuseUnchanged: boolean;
    writeCheckpoint: boolean;
};
type SourceResult =
    | { kind: 'ignored' }
    | { kind: 'retired'; path: string }
    | { kind: 'empty'; update?: SourceWrite }
    | { kind: 'readable' | 'quarantined' | 'emptied'; snapshot: CodexSnapshot; update?: SourceWrite }
    | { kind: 'unavailable'; snapshot?: CodexSnapshot; update?: SourceWrite; retirementCandidate?: CodexSnapshot };

function toolBoundaryGap(turn: CodexTurn) {
    return turn.gaps.includes('binding_boundary') && turn.gaps.some(gap => gap.startsWith('unresolved_tool_pair:'));
}

// readTrace attaches message to SQLite metadata without the native name/output.
function compactTools(turn: CodexTurn) {
    return turn.records.some(record => {
        const raw = object(record.raw);
        return raw.type === 'response_item' && raw.message && (record.message.tool_calls?.length || record.message.tool_call_id);
    });
}

function sameCapturedTurn(turn: CodexTurn, saved: CodexTurn) {
    if (turn.rootTurnId !== saved.rootTurnId || turn.status !== saved.status || turn.records.length !== saved.records.length) return false;
    const byId = new Map(saved.records.map(record => [record.sourceId, record]));
    return turn.records.every(record => {
        const old = byId.get(record.sourceId);
        if (!old || old.sourceOrdinal !== record.sourceOrdinal) return false;
        byId.delete(record.sourceId);
        const message = isTraceControl(record) ? record.message : normalizeTaskTrace('codex-cli', record)?.message;
        return message && isDeepStrictEqual(JSON.parse(JSON.stringify(message)), old.message);
    });
}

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

function reconcileSources(results: SourceResult[]) {
    const readable = results.flatMap(result => result.kind === 'readable' ? [result.snapshot] : []);
    const retired = new Set<string>();
    for (const result of results) {
        if (result.kind === 'retired') retired.add(result.path);
        if (result.kind !== 'unavailable' || !result.retirementCandidate) continue;
        const prior = result.retirementCandidate;
        if (readable.some(next => coversSource(next, prior))) retired.add(prior.sourcePath);
    }
    const retained = results.flatMap(result =>
        'snapshot' in result && result.snapshot && !retired.has(result.snapshot.sourcePath) ? [result.snapshot] : []);
    const updates = results.flatMap(result => 'update' in result && result.update ? [result.update] : []);
    const changedPaths = new Set(updates.map(update => update.path));
    const changed = updates.length > 0 || retired.size > 0;
    return { retired, retained, updatedReaders: readable.filter(snapshot => changedPaths.has(snapshot.sourcePath)), updates, changed, changedSnapshots: retained.filter(snapshot => changedPaths.has(snapshot.sourcePath)) };
}

/** Metadata discovery never follows directory symlinks or reads task bodies. */
export async function sourceFiles(directory: string, depth = 4): Promise<string[]> {
    if (archivedRollout(directory)) return [];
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

/** Hooks, recovery and polling all feed the same persistent source readers. */
export class CodexCapture extends CodexSources {
    private running: Promise<boolean> | undefined;
    private lastScan = 0;
    private scannedHeaders = new Map(this.headerStats);
    private pendingSources = new Map<string, CodexReaderState>();
    private reader?: Worker;
    private stopping?: Promise<number>;
    private requests = new Map<string, { resolve: (value: unknown) => void; reject: (error: Error) => void }>();
    private readers = new Map<string, {updatedAt: string; state: CodexReaderState; snapshot?: CodexSnapshot}>();
    constructor(privateStore: Store, options: CodexCaptureOptions = {}) {
        const home = process.env.CODEX_HOME || join(homedir(), '.codex');
        super(options.codexRoots ?? [join(home, 'sessions')]);
        this.store = privateStore;
        if (isMainThread) this.store.db.exec(`CREATE TABLE IF NOT EXISTS codex_receipts(
            id TEXT PRIMARY KEY,event TEXT NOT NULL,status TEXT NOT NULL DEFAULT 'pending',createdAt TEXT NOT NULL,error TEXT);
            CREATE TABLE IF NOT EXISTS codex_sources(
            path TEXT PRIMARY KEY,state TEXT,nativeSessionId TEXT,error TEXT,updatedAt TEXT NOT NULL,activityAt TEXT);
            CREATE INDEX IF NOT EXISTS codex_sources_metadata ON codex_sources(path,nativeSessionId,error,updatedAt);`);
    }
    private store: Store;
    // Capture still reconciles the readable copies when a mirror is inaccessible.
    protected override checkReadError() {}
    close() {
        this.clearSources(); this.scannedHeaders.clear(); this.pendingSources.clear(); this.readers.clear();
        return this.stopping ??= this.reader?.terminate();
    }
    private read(forceDiscovery: boolean, scan?: Scan): Promise<CapturePlan | undefined> {
        return this.request<CapturePlan>({capture: true, forceDiscovery, scan});
    }
    private request<T>(operation: CaptureRead | SourceLookup): Promise<T | undefined> {
        if (this.closed) return Promise.resolve(undefined);
        if (!this.store.db.location()) return ('capture' in operation ? this.plan(operation.forceDiscovery, operation.scan) : this.lookup(operation)) as Promise<T | undefined>;
        const worker = this.reader ??= this.startReader();
        const id = randomUUID();
        return new Promise((resolve, reject) => {
            this.requests.set(id, { resolve: value => resolve(value as T | undefined), reject });
            try { worker.postMessage({...operation, id, config: this.store.config?.value} satisfies CodexReadRequest); }
            catch (error) { this.requests.delete(id); reject(error); }
        });
    }
    private startReader() {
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
            this.reader = undefined;
            for (const request of this.requests.values()) {
                if (this.closed) request.resolve(undefined);
                else request.reject(failure ?? new Error('Codex 读取线程已停止'));
            }
            this.requests.clear();
        });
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
    private scanDue() { return Date.now() - this.lastScan >= 2_000; }
    get pendingFlush() { return this.running; }
    async flush(forceDiscovery = false, source: 'poll' | 'hook' = 'poll'): Promise<boolean> {
        if (this.closed) return false;
        if (!this.store.memory.captureStart('codex-cli')) {
            this.pendingSources.clear(); return false;
        }
        const shouldScan = () => forceDiscovery || source === 'poll' && this.scanDue();
        while (this.running) {
            const changed = await this.running;
            if (this.closed || !shouldScan() && !this.hasNewReceipt()) return changed;
        }
        if (!shouldScan() && !this.hasNewReceipt()) return false;
        const admission = this.admission();
        let paused: CapturePlan | undefined;
        let remaining: string[] | undefined;
        let scan = shouldScan();
        let changed = false;
        do {
            const live = this.hasNewReceipt();
            const work = (async () => {
                // A targeted Hook must not restart the general polling interval.
                const changes = !live && (paused || remaining) && this.scanDue();
                const background = !live && !changes;
                const start = background && !paused && !remaining;
                if (start) this.lastScan = Date.now();
                const pass = changes ? {pending: paused?.updates.map(update => update.path) ?? []} : {remaining};
                const plan = background && paused ? paused : await this.read(start && forceDiscovery, live ? undefined : pass);
                if (!plan || this.closed || admission !== this.admission()) { scan = false; return false; }
                if (plan !== paused) {
                    this.headers = new Map(plan.headers.map(header => [header.path, header]));
                    this.pendingSources = new Map(plan.pending);
                }
                if (background) {
                    paused = undefined;
                    remaining = plan.remaining;
                    scan = !!remaining;
                } else if (changes && plan.remaining) {
                    remaining = [...new Set([...plan.remaining, ...(remaining ?? [])])];
                    if (paused) paused.remaining = remaining;
                } else if (live && paused) {
                    // The live pass owns its whole session family. Keep unrelated
                    // rounds and checkpoints in the original replay order.
                    const replaced = new Set([...plan.retired, ...plan.updates.map(update => update.path)]);
                    const paths = new Map(paused.rootPaths);
                    paused.rootGroups = paused.rootGroups.filter(group => group.some(root =>
                        !paths.has(root) || paths.get(root)!.some(path => !replaced.has(path))));
                    paused.changedSnapshots = paused.changedSnapshots.filter(snapshot => !replaced.has(snapshot.sourcePath));
                    paused.updates = paused.updates.filter(update => !replaced.has(update.path));
                    for (const path of replaced) paused.retired.delete(path);
                }
                const hasRounds = plan.rootGroups.length > 0;
                if ((plan.changed || plan.events.length) && await this.commitSources(plan, admission, background) === false) {
                    paused = plan;
                    scan = true;
                }
                // Even a slow incremental pass must leave time for the suspended work.
                if (changes) this.lastScan = Date.now();
                return hasRounds;
            })();
            this.running = work;
            try { changed = await work || changed; }
            finally { if (this.running === work) this.running = undefined; }
        } while (scan && !this.closed);
        return changed;
    }
    private admission() {
        return JSON.stringify([this.store.memory.captureStart('codex-cli'),
            this.store.codexExpiryRevision]);
    }
    /** Read-only planning also runs in the existing history reader Worker. */
    async plan(forceDiscovery: boolean, scan?: Scan): Promise<CapturePlan | undefined> {
        const receipts = this.store.rows("SELECT id,event,error FROM codex_receipts WHERE status='pending' ORDER BY createdAt,id") as unknown as Receipt[];
        const fresh = !scan && !forceDiscovery && receipts.some(receipt => !receipt.error);
        // New notices belong to the live pass, including those arriving during a scan.
        const notices = scan?.pending ? [] : receipts.filter(receipt => scan ? !!receipt.error : !fresh || !receipt.error);
        let events: ReceiptEvent[] = notices.map(receipt => ({ receipt, event: JSON.parse(receipt.event) as AgentEvent }));
        const previous = new Map((this.store.rows('SELECT path,nativeSessionId,error,updatedAt FROM codex_sources') as unknown as Source[])
            .filter(source => !archivedRollout(source.path)).map(source => [source.path, source]));
        if (!this.store.memory.captureStart('codex-cli')) { this.pendingSources.clear(); return; }
        const selected = scan?.remaining ? new Set(scan.remaining) : await this.selectSources(previous, events, forceDiscovery);
        const family = (id: string) => this.owner(id)?.id ?? id;
        const ownerOf = (path: string) => family(this.headers.get(path)?.id ?? previous.get(path)?.nativeSessionId ?? path);
        if (scan?.pending || fresh) {
            // refreshHeaders reuses the same object until the file fingerprint changes.
            // Lookups can refresh it too, so compare with the last scan, not the last lookup.
            const sessions = scan?.pending
                ? new Set([...selected].filter(path => this.scannedHeaders.get(path) !== this.headerStats.get(path)).map(ownerOf))
                : new Set(events.map(({event}) => family(event.nativeSessionId)));
            for (const path of selected) if (!sessions.has(ownerOf(path))) selected.delete(path);
        }
        if (scan && !scan.remaining) this.scannedHeaders = new Map(this.headerStats);
        // Keep mirrors, pages and descendant sessions in the same reconciliation pass.
        const families = new Map<string, string[]>();
        for (const path of [...selected].sort()) {
            const id = ownerOf(path);
            if (!families.has(id)) families.set(id, []);
            families.get(id)!.push(path);
        }
        // A partially committed source still has its old SQLite checkpoint. Resume
        // that family after its checkpoint lands instead of replaying the prefix.
        const deferred = new Set(scan?.pending?.map(ownerOf));
        const started = performance.now();
        const remaining: string[] = [];
        const results: SourceResult[] = [];
        const before = new Map<string, CodexSnapshot>();
        const processed = new Set<string>();
        for (const [id, paths] of families) {
            // Bound both cheap scans and expensive parses. Never split a family.
            if (deferred.has(id) || (scan && processed.size > 0 &&
                (processed.size >= 32 || performance.now() - started >= 150))) {
                remaining.push(...paths);
                continue;
            }
            processed.add(id);
            for (const path of paths) {
                if (this.closed) return;
                const saved = previous.get(path);
                const recovery = this.recoverSource(path, saved);
                const prior = recovery.state?.parser.snapshot ?? recovery.captured;
                if (prior) before.set(path, prior);
                try {
                    if (!recovery.admitted) {
                        // Previous readers admitted guardian reviews. Detach only the same
                        // reclassified thread, never a replacement at the old path.
                        const header = this.headers.get(path);
                        if (header?.sourceKind === 'background' && prior?.sourceKind === 'subagent' && header.id === prior.nativeSessionId
                            && header.parent === prior.parentNativeSessionId && header.cwd === prior.cwd)
                            results.push({kind:'retired', path});
                        else results.push(recovery.state ? quarantinedSource(path, recovery.state, saved) : { kind: 'ignored' });
                        continue;
                    }
                    const cached = this.readers.get(path);
                    const read = await readCodexRollout(path, recovery.replay ? undefined : recovery.state,
                        recovery.reuseUnchanged && cached?.state === recovery.state ? cached?.snapshot : undefined);
                    if (this.closed) return;
                    const result = this.acceptRead(path, saved, recovery, read);
                    // A fingerprint refresh leaves the admitted turns unchanged. Parser
                    // checkpoints also contain empty boundaries, which are never stored as turns.
                    if (!read.changed && recovery.reuseUnchanged) before.set(path, read.snapshot);
                    results.push(result);
                    if (result.kind === 'readable') {
                        this.pendingSources.delete(path);
                        this.readers.set(path, {updatedAt: saved?.updatedAt ?? '', state: read.state, snapshot: result.snapshot});
                    }
                } catch (error) {
                    if (this.closed) return;
                    results.push(this.unavailableSource(path, saved, recovery.state, error));
                }
            }
        }
        if (this.closed) return;
        if (remaining.length || scan?.remaining) events = events.filter(({event}) => processed.has(family(event.nativeSessionId)));
        const plan = reconcileSources(results);
        const rootIds = new Set<string>();
        const repaired = new Set<string>();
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
                if (old && toolBoundaryGap(old) && !turn.gaps.length) repaired.add(turn.rootTurnId);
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
            // Filtered boundaries are parser state, not previously committed rounds.
            for (const turn of oldTurns.values()) if (turn.records.length || !turn.gaps.includes('binding_boundary')) changedRoots.add(turn.rootTurnId);
            for (const root of changedRoots) {
                rootIds.add(root);
                const paths = rootPaths.get(root) ?? new Set<string>(); paths.add(snapshot.sourcePath); rootPaths.set(root, paths);
            }
        }
        for (const path of plan.retired) for (const turn of before.get(path)?.turns ?? []) rootIds.add(turn.rootTurnId);
        // Compare complete source evidence in the Worker; transfer only changed rounds.
        plan.changedSnapshots = plan.changedSnapshots.map(snapshot => ({...snapshot, turns: snapshot.turns.filter(turn => rootIds.has(turn.rootTurnId))}));
        plan.updates = plan.updates.filter(update => !plan.retired.has(update.path));
        for (const path of plan.retired) { this.forgetSource(path); this.readers.delete(path); this.pendingSources.delete(path); }
        const changedFiles = new Set(plan.changedSnapshots.filter(snapshot => snapshot.turns.length).map(snapshot => snapshot.sourcePath));
        for (const update of plan.updates) {
            if (update.error) this.pendingSources.delete(update.path);
            if (update.state) {
                update.nativeSessionId = update.state.parser.snapshot.nativeSessionId;
                update.updatedAt = now();
                if (!update.error) update.activityAt = isoTime(update.state.modifiedAt);
                this.readers.set(update.path, {updatedAt: update.updatedAt, state: update.state, snapshot: this.readers.get(update.path)?.snapshot});
                // Keep upgrades of unchanged files off the main thread.
                if (!changedFiles.has(update.path)) {
                    update.checkpoint = this.store.codex.checkpoint(update.state);
                    update.state = null;
                }
            }
        }
        plan.updatedReaders = plan.updatedReaders.map(snapshot => ({...snapshot, turns: []}));
        // A child Hook may name the owner session but carry the child's turn ID.
        // Only a successful read in this pass can corroborate a stored execution mapping.
        for (const item of events) {
            const {event} = item;
            if (event.event !== 'trace-available' || !event.nativeTurnId) continue;
            const raw = object(event.raw), child = textField(raw, 'agent_id', 'agentId');
            if (!child || (raw.agent_id && raw.agentId && raw.agent_id !== raw.agentId)) continue;
            if (results.some(result => result.kind === 'readable' && result.snapshot.sourceKind === 'subagent'
                && result.snapshot.nativeSessionId === child && !result.snapshot.gaps.length
                && result.snapshot.turns.some(turn => turn.nativeTurnId === event.nativeTurnId))
                && this.owner(child)?.id === event.nativeSessionId
                && results.some(result => result.kind === 'readable' && result.snapshot.nativeSessionId === event.nativeSessionId
                    && result.snapshot.sourceKind === 'user')) item.childId = child;
        }
        plan.retained = plan.retained.filter(snapshot => events.some(({event}) => event.nativeSessionId === snapshot.nativeSessionId)).map(snapshot => ({...snapshot, turns: snapshot.turns.map(turn => ({...turn, records: []}))}));
        return {...plan, remaining: remaining.length ? remaining : undefined, repaired, rootGroups: [...new Set([...rootIds].map(root => relatedRoots.get(root) ?? new Set([root])))].map(group => [...group]), rootPaths: [...rootPaths].map(([root, paths]) => [root, [...paths]]), events, headers: [...this.headers.values()], pending: [...this.pendingSources].map(([path, state]) => [path, {...state, parser: {...state.parser, pending: [], snapshot: {...state.parser.snapshot, turns: []}}}])};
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
                const state = body ? this.store.codex.restoreCheckpoint(path, String(body)) : undefined;
                if (state && restoreCodexReader(state)) {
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
            if (this.headers.get(path)?.sourceKind === 'background' || session && this.store.memory.localSession(this.store.session(String(session.id))!)) selected.add(path);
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
            : saved.state ? this.store.codex.restoreCheckpoint(path, saved.state) : undefined : this.pendingSources.get(path);
        if (saved && checkpoint && checkpoint !== cached?.state) this.readers.set(path, {updatedAt: saved.updatedAt, state: checkpoint});
        const state = restoreCodexReader(checkpoint);
        const scope = this.scopeFor(this.headers.get(path)?.id ?? '');
        const rebound = !!saved && !!scope && (!!scope.enabledAt && scope.enabledAt > saved.updatedAt);
        // Only cold, compact checkpoints need a native reread. Keep the prior
        // state available for identity checks and unavailable-source handling.
        const replay = !!state && state !== cached?.state && !state.parser.checkedCompactTools && state.parser.snapshot.turns.some(compactTools);
        const recover = !!saved?.error || !state || rebound || replay;
        const captured = recover ? this.capturedSnapshot(path) : undefined;
        let restored = false;
        if (state && captured && !replay) {
            const turns = new Map(state.parser.snapshot.turns.map(turn => [turn.nativeTurnId, turn]));
            for (const turn of captured.turns) {
                const prior = turns.get(turn.nativeTurnId), ids = new Set(prior?.records.map(record => record.sourceId) ?? []);
                if (turn.records.some(record => !ids.has(record.sourceId))) { turns.set(turn.nativeTurnId, turn); restored = true; }
            }
            if (restored) state.parser.snapshot.turns = [...turns.values()];
        }
        if (state && (restored || state !== cached?.state)) filterRecoveredReasoning(state.parser);
        return { state, captured, replay, admitted: !!scope, reuseUnchanged: !!saved && !recover,
            writeCheckpoint: state !== checkpoint || restored || !saved || !!saved.error || rebound };
    }
    private acceptRead(path: string, saved: Source | undefined, recovery: SourceRecovery,
        read: Awaited<ReturnType<typeof readCodexRollout>>): SourceResult {
        const { state, captured } = recovery;
        const update = read.changed || recovery.writeCheckpoint || read.state !== state
            ? { path, state: read.state, error: null } : undefined;
        // Empty readers need a file checkpoint and first-prompt context, but no round or source metadata.
        const empty = (): SourceResult => {
            if (!saved && !read.state.parser.pending.length && read.state.byteOffset===read.state.observedSize
                && read.state.modifiedAt<Date.parse(sourceCutoff())) return {kind:'ignored'};
            this.pendingSources.set(path, read.state);
            return { kind: 'empty', update };
        };
        if (!read.changed && recovery.reuseUnchanged) {
            // This installation has already admitted these records. Retain
            // the snapshot for archive and receipt checks without rewriting it.
            read.snapshot.turns = read.snapshot.turns.filter(turn => turn.records.length);
            if (!read.snapshot.turns.length) return empty();
            const gaps = this.store.row('SELECT gaps FROM codex_source_meta WHERE sourcePath=?', path)?.gaps;
            return { kind: 'readable', snapshot: read.snapshot,
                update: update ?? (gaps !== JSON.stringify(read.snapshot.gaps) ? {path, state: read.state, error: null} : undefined) };
        }
        const readScope = this.scopeFor(read.snapshot.nativeSessionId);
        if (!readScope) return { kind: 'ignored' };
        // Resolve after the asynchronous read and reuse only for this synchronous filter.
        const allows = (time?: string) => {
            const timestamp = isoTime(time);
            return !!readScope.enabledAt && (!timestamp || readScope.enabledAt <= timestamp);
        };
        const prior = state?.parser.snapshot;
        let previous = captured ?? prior;
        const checked = recovery.replay || state?.parser.checkedCompactTools;
        if (checked) read.state.parser.checkedCompactTools = true;
        if (previous && (previous.nativeSessionId !== read.snapshot.nativeSessionId || previous.cwd !== read.snapshot.cwd
            || previous.parentNativeSessionId !== read.snapshot.parentNativeSessionId)) {
            if (state) return quarantinedSource(path, state, saved);
            return { kind: 'ignored' };
        }
        // Recheck a previously inconclusive repair when the source changes.
        // A compact event is never sufficient evidence of a native tool pair.
        if (previous && !read.snapshot.gaps.length && (captured || checked)) {
            const parsed = new Map(read.snapshot.turns.map(turn => [turn.nativeTurnId, turn]));
            const turns = previous.turns.map(saved => {
                const turn = parsed.get(saved.nativeTurnId);
                // A truncated source is not a deletion of previously captured history.
                if (!turn && !read.snapshot.rolledBack && toolBoundaryGap(saved) && !allows(saved.startedAt)) {
                    read.snapshot.turns.push(saved);
                    read.state.parser.snapshot.turns.push(saved);
                }
                if (!turn || allows(turn.startedAt) || turn.gaps.length || !compactTools(saved)) return saved;
                if (saved.gaps.length && (!toolBoundaryGap(saved)
                    || saved.gaps.some(g => g !== 'binding_boundary' && !g.startsWith('unresolved_tool_pair:')))) return saved;
                return sameCapturedTurn(turn, saved) ? turn : saved;
            });
            previous = { ...previous, turns };
        }
        omitCodexPrefix(this.store,read.snapshot);
        const prefix = omitCodexPrefix(this.store,read.state.parser.snapshot);
        if (prefix) read.state.parser.expiredPrefix=prefix;
        this.filter(read.snapshot, allows, false, previous);
        this.filter(read.state.parser.snapshot, allows, true, previous);
        read.state.parser.pending = read.state.parser.pending.filter(item => allows(this.store.memory.recordTime(item.raw)));
        if (!read.snapshot.turns.some(turn => turn.records.length)) {
            if (prior?.turns.some(turn => turn.records.length)) {
                return { kind: 'emptied', snapshot: withGap(prior, `source_empty_after_capture:${path}`),
                    update: sourceError(path, state, saved, `Codex 原有轨迹已变为空源，保留已有记录: ${path}`) };
            }
            return empty();
        }
        return { kind: 'readable', snapshot: read.snapshot, update };
    }
    private unavailableSource(path: string, saved: Source | undefined, state: CodexReaderState | undefined, error: unknown): SourceResult {
        const code = object(error).code;
        if (!saved && state && !state.parser.snapshot.turns.some(turn => turn.records.length) && code === 'ENOENT') {
            this.pendingSources.delete(path);
            this.forgetSource(path);
            return { kind: 'ignored' };
        }
        const message = `Codex 源暂不可读: ${path} (${String(code ?? 'read_error')})`;
        // Unread bytes and unattributed events prevent proving archive coverage.
        const retirementCandidate = code === 'ENOENT' && state && state.byteOffset === state.observedSize && !state.parser.pending.length
            ? state.parser.snapshot : undefined;
        return { kind: 'unavailable', snapshot: state && withGap(state.parser.snapshot, `source_unavailable:${path}`),
            retirementCandidate, update: sourceError(path, state, saved, message) };
    }
    private async commitSources(plan: CapturePlan, admission: string, background: boolean) {
        const liveScopes = new Map<string, string>();
        for (const snapshot of plan.changedSnapshots) {
            const scope = this.scopeFor(snapshot.nativeSessionId);
            if (scope && snapshot.turns.some(turn => turn.records.length)) {
                const local = this.scopeFor(snapshot.nativeSessionId, undefined, true);
                if (local) liveScopes.set(snapshot.sourcePath, local.id);
            }
        }
        const rootPaths = new Map(plan.rootPaths);
        const interrupted = () => background && (this.hasNewReceipt() || this.scanDue());
        const pause = async (start: number) => {
            // Spend at most two fifths of the event loop on historical writes.
            if (background) await delay(Math.ceil((performance.now() - start) * 1.5));
            else await yieldToIO();
        };
        for (const [index, roots] of plan.rootGroups.entries()) {
            const start = performance.now();
            if (interrupted()) { plan.rootGroups.splice(0, index); return false; }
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
                this.store.prepareCodexUploads(true, result.rootIds, plan.repaired);
                this.store.db.exec('COMMIT');
            } catch (error) { this.store.db.exec('ROLLBACK'); throw error; }
            await pause(start);
        }
        plan.rootGroups.length = 0;
        for (const [index, update] of plan.updates.entries()) {
            const start = performance.now();
            if (interrupted()) { plan.updates.splice(0, index); return false; }
            if (this.closed || admission !== this.admission()) return;
            this.store.requireCaptureSpace();
            // Only reference messages after their complete root group has committed.
            // A cold scan may be the first complete evidence available for legacy hashes.
            if (update.state && this.store.row(`SELECT 1 FROM expired_trace_sources
                WHERE agentType='codex-cli' AND nativeSessionId=? AND covered=0 LIMIT 1`,update.state.parser.snapshot.nativeSessionId)) {
                this.store.db.exec('BEGIN IMMEDIATE');
                try { rememberCodexPrefix(this.store,update.state); this.store.db.exec('COMMIT'); }
                catch (error) { this.store.db.exec('ROLLBACK'); throw error; }
            }
            const checkpoint = update.state ? this.store.codex.checkpoint(update.state) : update.checkpoint ?? null;
            this.store.db.prepare(`INSERT INTO codex_sources(path,state,nativeSessionId,error,updatedAt,activityAt) VALUES(?,?,?,?,?,?)
                ON CONFLICT(path) DO UPDATE SET state=excluded.state,nativeSessionId=excluded.nativeSessionId,error=excluded.error,updatedAt=excluded.updatedAt,
                activityAt=CASE WHEN excluded.error IS NULL THEN excluded.activityAt ELSE coalesce(codex_sources.activityAt,excluded.activityAt) END`)
                .run(update.path, checkpoint, update.nativeSessionId ?? null, update.error, update.updatedAt ?? now(), update.activityAt ?? now());
            if (update.error) this.store.diagnostic(update.error);
            await pause(start);
        }
        if (this.closed || admission !== this.admission()) return;
        this.store.db.exec('BEGIN');
        try {
            for (const path of plan.retired) {
                this.store.db.prepare('DELETE FROM codex_source_meta WHERE sourcePath=?').run(path);
                this.store.db.prepare('DELETE FROM codex_sources WHERE path=?').run(path);
                this.forgetSource(path);
            }
            const childOwner = this.store.db.prepare(`SELECT 1 FROM codex_execution_map m JOIN sessions s ON s.id=m.ownerSessionId
                WHERE m.nativeSessionId=? AND m.nativeTurnId=? AND s.nativeSessionId=?`);
            for (const { receipt, event, childId } of plan.events) {
                const empty = [...this.pendingSources.values()].some(state => state.parser.snapshot.nativeSessionId === event.nativeSessionId);
                if (empty && event.event !== 'turn-start' && !textField(object(event.raw), 'agent_id', 'agentId')) {
                    this.store.db.prepare('DELETE FROM codex_receipts WHERE id=?').run(receipt.id);
                    continue;
                }
                const sources = plan.retained.filter(snapshot => snapshot.nativeSessionId === event.nativeSessionId);
                const found = sources.find(snapshot => snapshot.sourceKind !== 'unknown');
                const resolved = found?.sourceKind === 'background' || !!found && (!event.nativeTurnId
                    || sources.some(snapshot => snapshot.turns.some(turn => turn.nativeTurnId === event.nativeTurnId))
                    || childId && childOwner.get(childId, event.nativeTurnId, event.nativeSessionId));
                this.store.db.prepare('UPDATE codex_receipts SET status=?,error=? WHERE id=?').run(resolved ? found!.sourceKind === 'background' ? 'filtered' : 'processed' : 'pending', resolved ? null : '等待原始会话和对应执行轮落盘', receipt.id);
            }
            this.store.db.exec('COMMIT');
        } catch (error) { this.store.db.exec('ROLLBACK'); throw error; }
    }
    private owner(nativeSessionId: string): Header | undefined {
        const seen = new Set<string>();
        let id: string | undefined = nativeSessionId;
        while (id && !seen.has(id)) {
            seen.add(id);
            const header = [...this.headers.values()].find(candidate => candidate.id === id);
            if (header?.sourceKind === 'user') return header;
            if (header?.sourceKind !== 'subagent') return;
            id = header.parent;
        }
    }
    private scopeFor(nativeSessionId: string, bySession?: Map<string, MemoryScope | undefined>, create = false) {
        const header = this.owner(nativeSessionId);
        if (!header) return;
        if (bySession?.has(header.id)) return bySession.get(header.id);
        const scope = this.store.memory.local('codex-cli', header.cwd, create, header.id);
        bySession?.set(header.id, scope);
        return scope;
    }
    async sessionDirectory(nativeSessionId: string): Promise<string | undefined> {
        if (this.closed) return;
        if (isMainThread && this.store.db.location()) return this.request<string>({lookup: 'directory', nativeSessionId});
        return super.sessionDirectory(nativeSessionId);
    }
    async toolTurn(nativeSessionId: string, nativeTurnId: string): Promise<{ cwd: string; startedAt?: string } | undefined> {
        if (this.closed) return;
        if (isMainThread && this.store.db.location()) return this.request<{cwd: string; startedAt?: string}>({lookup: 'turn', nativeSessionId, nativeTurnId});
        return super.toolTurn(nativeSessionId, nativeTurnId);
    }
    async initializationStart(nativeSessionId: string, nativeTurnId?: string): Promise<string | undefined> {
        if (this.closed) return;
        if (isMainThread && this.store.db.location()) return this.request<string>({lookup: 'initialization', nativeSessionId, nativeTurnId});
        return super.initializationStart(nativeSessionId, nativeTurnId);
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
            const saved = prior.get(turn.nativeTurnId);
            const sameTurn = saved && snapshot.nativeSessionId === previous?.nativeSessionId && turn.rootTurnId === saved.rootTurnId;
            // An unverified repair must leave the existing gap and local evidence intact.
            if (sameTurn && toolBoundaryGap(saved) && !turn.records.some(record => allows(record.message.chat_time ?? turn.startedAt))) return [saved];
            const captured = new Map(saved?.records.map(record => [record.sourceId, record]) ?? []);
            // Preserve earlier local evidence across a fresh installation.
            // Only IDs still present in the verified source can retain their association.
            const records = turn.records.flatMap(record => allows(record.message.chat_time ?? turn.startedAt ?? snapshot.startedAt) ? [record] : captured.has(record.sourceId) ? [captured.get(record.sourceId)!] : []);
            if (!records.length && !retainBoundaries) return [];
            const expectedChildren = turn.expectedChildren.filter(child => allows(child.dispatchedAt) || records.some(record =>
                record.sourceOrdinal === child.sourceOrdinal || record.message.tool_calls?.some(call => object(call).id === child.callId)));
            if (sameTurn && records.length && !records.some(record => allows(record.message.chat_time))
                && records.length === captured.size && records.length === turn.records.length && !turn.gaps.length)
                return [{ ...saved, records, expectedChildren }];
            const boundary = records.length < turn.records.length || !allows(turn.startedAt);
            return [{ ...turn, records, expectedChildren,
                gaps: boundary ? [...new Set([...turn.gaps, 'binding_boundary'])] : turn.gaps }];
        });
    }
    async context(event: AgentEvent, deadlineAt = event.deadlineAt ?? currentBudget().deadlineAt) {
        const expired = () => { try { throwIfExpired(deadlineAt); return false; } catch { return true; } };
        if (expired()) { this.enqueue(event); return undefined; }
        if (!await this.activation(event) || this.closed) return undefined;
        this.enqueue(event);
        if (expired()) return undefined;
        await this.flush(false, 'hook');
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
            const source = [...this.pendingSources.values()].find(state => state.parser.snapshot.nativeSessionId === event.nativeSessionId)?.parser.snapshot;
            return this.store.reserveCodexContext(event.nativeSessionId, event.nativeTurnId, textField(raw, 'root_turn_id') ?? textField(attribution, 'root_turn_id'), source);
        }
        return undefined;
    }
}
