import { lookup } from 'node:dns';
import { DirectoryConflict } from '../storage/directory-identity.ts';
import { sidebarAgent, sidebarKey } from '../adapters/_shared/sidebar-project.ts';
import { KimiCalls } from './kimi-calls.ts';
import { captureTurn } from '../storage/turn-capture.ts';
import { recoverCaptures, type CaptureInboxSnapshot } from '../adapters/_shared/capture-inbox.ts';
import { createHmac, timingSafeEqual } from 'node:crypto';
import { setImmediate as yieldToIO } from 'node:timers/promises';
import { setTimeout as delay } from 'node:timers/promises';
import { realpathSync, watchFile, unwatchFile } from 'node:fs';
import { Worker } from 'node:worker_threads';
import { CodexSearchReader } from './codex-search-reader.ts';
import { SearchIdentity } from './search-identity.ts';
import { FileBusy, FileIO } from './file-io.ts';
import { ProjectNames } from './project-names.ts';
import { qwenworkRecords } from '../adapters/qwenwork-cn/capture.ts';
import { isoTime, object } from '../adapters/_shared/transcript.ts';
import { ClaudeProjectHeaders } from '../adapters/claude-code/projects.ts';
import { ClaudeCapture } from '../adapters/claude-code/capture.ts';
import { CursorCapture } from '../adapters/cursor-cli/capture.ts';
import { CopilotCapture } from '../adapters/copilot-cli/capture.ts';
import { DoubaoRuntime } from '../adapters/doubao-work/runtime.ts';
import { PrimeCapture } from '../adapters/prime-agent/capture.ts';
import { workbuddyConfigDir } from '../adapters/workbuddy/paths.ts';
import { profile as workbuddyProfile } from '../adapters/workbuddy/profile.ts';
import { readSessionTitles } from '../adapters/session-titles.ts';
import { basename, dirname, isAbsolute, join, resolve } from 'node:path';
import { Configuration, connectionError, connectionIdentity } from '../config/config.ts';
import { trimTarget, trimThreshold } from '../storage/capture-capacity.ts';
import { Store, isSqliteBusy, type Session } from '../storage/store.ts';
import { CloudClient, uploadLimitError, type CloudBudget, type CloudContext, type CloudFailure } from '../cloud/client.ts';
import { PersonalCloud } from '../cloud/personal.ts';
import { failure, ReadFailure, isCloudStatus, operationFailure, type CloudStatus, type ErrorDetail } from '../cloud/errors.ts';
import { bindingSnapshot } from './memory-access.ts';
import { contextScope, personalMemory } from './personal.ts';
import { deliverRecall, pruneRecallFiles, recallText } from '../recall/delivery.ts';
import { topicContent, overviewText } from '../recall/format.ts';
import type { AgentEvent, EventResult, RetrievalStatus } from '../adapters/types.ts';
import { CodexCapture, type CodexCaptureOptions } from './codex-capture.ts';
import { ShellCalls, mcpCallSignature } from './shell-calls.ts';
import { AutomaticHistory } from './automatic-history.ts';
import { SpaceAccess } from './space-access.ts';
import { AutomaticSpace } from './automatic-space.ts';
import { addMemory } from './add.ts';
export type { AddResult } from './add.ts';
import { HistoryService } from './history.ts';
import { Deliveries, retryDelay, type UploadTarget } from '../storage/deliveries.ts';
import { migrateUserId } from '../storage/user-id-migration.ts';
import { discoverProjectCatalog, discoverProjects, isWorkBuddyTemporaryDirectory, type Project } from '../adapters/projects.ts';
import { adapterInstalled, installAdapter, listInstalledAgents, uninstallAdapter } from '../adapters/installer.ts';
import { profiles, integrations } from '../adapters/registry.ts';
import { codexAuthorization } from '../adapters/codex-cli/authorization.ts';
import type { CreationContext, CreationIdentity } from '../storage/create-contexts.ts';
import { throwIfExpired, withDeadline, type RequestBudget } from '../adapters/_shared/deadline.ts';
export type SearchStatus = RetrievalStatus | CloudStatus | 'NOT_BOUND';
export interface SearchResult {
    ok: boolean;
    status: SearchStatus;
    data: { content: string } | null;
    error: ErrorDetail | null;
}
const unknownSpaceCreation = 'Space creation is unconfirmed. Check your account for duplicates. You can retry or bind an existing Space.';
const creatingSpace = 'Space creation is in progress. Try again shortly.';

export interface CreateResult {
    ok: boolean;
    status: 'CREATED' | 'INVALID_INPUT' | 'CONTEXT_MISSING' | 'UNAVAILABLE' | 'CREATE_UNCERTAIN' | 'BINDING_FAILED';
    data: { spaceId: string; spaceName: string; agentType: string; root: string; projectId: string; scopeId: string; uploadStartsNextTurn: false; overview: string | null } | null;
    error: { message: string; spaceId?: string } | null;
}
export interface BindResult {
    ok: boolean;
    status: 'BOUND' | 'ALREADY_BOUND' | 'INVALID_INPUT' | 'CONTEXT_MISSING' | 'UNAVAILABLE';
    data: { spaceId: string; spaceName: string; agentType: string; root: string; projectId: string; scopeId: string; uploadStartsNextTurn: true; overview: string | null } | null;
    error: { message: string } | null;
}
export interface SpacesResult {
    ok: boolean;
    status: 'FOUND' | 'EMPTY' | 'INVALID_INPUT' | 'CONTEXT_MISSING' | 'UNAVAILABLE';
    data: { agentType: string; root: string; spaces: { spaceId: string; name: string }[]; notice?: string } | null;
    error: { message: string } | null;
}
export interface UnbindResult {
    ok: boolean;
    status: 'UNBOUND' | 'NOT_BOUND' | 'INVALID_INPUT' | 'CONTEXT_MISSING' | 'UNAVAILABLE';
    data: { agentType: string; root: string; spaceId: string; name: string; spaces: { spaceId: string; name: string }[] } | null;
    error: { message: string } | null;
}
interface TurnRetrieval {
    conversationId: string;
    query: string;
    scope: string;
    pending?: Promise<void>;
    result?: NonNullable<EventResult['retrieval']>;
    recallFile?: string;
}
export class PluginService {
    store: Store;
    config: Configuration;
    cloud: CloudClient;
    personal: PersonalCloud;
    private syncing: Promise<void> | null = null;
    private readonly capturing = new Map<string, Promise<void>>();
    private nextRecovery = 0;
    private captureInbox?: CaptureInboxSnapshot;
    private lastStorageStatus: ReturnType<Store['captureCapacity']>['status'] = 'ok';
    private uploading: Promise<void> | null = null;
    // Uploads are serial. Keep only the unsaved outcome, never the request body.
    private pendingResult?: {
        batchId: string; connectionId: string; spaceId: string; attempts: number;
        values: Record<string, unknown>; rejected: boolean;
    };
    private uploadRetryAt = 0;
    private sendingTo?: UploadTarget & { batchId: string };
    private readonly expireStalledUploads: boolean;
    private uploadThrottle?: { until: number; failures: number };
    private timer?: NodeJS.Timeout;
    private pruning?: Promise<void>;
    private backgroundTimer?: NodeJS.Timeout;
    private nextTitleRefresh = 0;
    private assignmentsDue = false;
    private fallbackTimer?: NodeJS.Timeout;
    private scheduledAt = Infinity;
    private background: 'idle' | 'running' | 'draining' = 'idle';
    private rerun = false;
    private stopping: Promise<void> | null = null;
    private overviewLoads = new Map<string, Promise<void>>();
    private readonly recallDirectory: string;
    private readonly dataDirectory: string;
    private turnRetrievals = new Map<string, TurnRetrieval>();
    private retrievalWork = new Set<Promise<void>>();
    private retrievalConnectionRevision = 0;
    private closed = false;
    private viewerReader?: Worker;
    private sessionRead?: Promise<ReturnType<Store['viewerSessions']>>;
    readonly codex: CodexCapture;
    readonly searchReader: CodexSearchReader;
    private sharedReadStall = new AbortController();
    private readonly pendingSearchLookups = new Set<() => void>();
    readonly keyedMcpCalls = new ShellCalls(input => this.bindMcpContext(input), mcpCallSignature);
    readonly grokMcpCalls = new ShellCalls(input => this.bindMcpContext(input), mcpCallSignature);
    readonly kimiCalls: KimiCalls;
    readonly shellCalls = new ShellCalls((input, search) => this.bindContext(input, search));
    readonly claude: ClaudeCapture;
    readonly cursor: CursorCapture;
    readonly copilot: CopilotCapture;
    readonly prime: PrimeCapture;
    readonly doubao: DoubaoRuntime;
    readonly history: HistoryService;
    readonly deliveries: Deliveries;
    readonly spaceAccess: SpaceAccess;
    private readonly automatic: AutomaticHistory;
    private readonly automaticSpace: AutomaticSpace;
    private preparing: Promise<void> | null = null;
    private liveQueued = true;
    readonly projectNames: ProjectNames;
    readonly io = new FileIO();
    private authorization?: ReturnType<typeof codexAuthorization.check>;
    private pendingReviews?: number;
    private readonly claudeHeaders = new ClaudeProjectHeaders();
    private directoryLoads = new Map<string, Promise<Project[]>>();
    private home?: string;
    private creations = new Map<string, Promise<CreateResult>>();
    constructor(dataDir: string, options: CodexCaptureOptions & { home?: string; expireStalledUploads?: boolean } = {}) {
        this.home = options.home;
        this.kimiCalls = new KimiCalls(this,options.home);
        this.dataDirectory = dataDir;
        this.recallDirectory = resolve(dataDir, 'recall-files');
        this.config = new Configuration(dataDir, { home: options.home });
        this.store = new Store(join(dataDir, 'memory.sqlite'), this.config, options.home);
        const report = (failure: CloudFailure) => this.store.tryDiagnostic('cloud', () => this.store.cloudDiagnostics.record(failure));
        this.cloud = new CloudClient(this.config, report);
        this.projectNames = new ProjectNames(this.store, this.io, error => this.diagnostic(error));
        this.personal = new PersonalCloud(this.config, report, this.cloud);
        this.claude = new ClaudeCapture(this.store);
        this.cursor = new CursorCapture(this.store, options.home);
        this.copilot = new CopilotCapture(this.store);
        this.doubao = new DoubaoRuntime(this.store, options.home, identity => this.initializeNativeSpace(identity));
        this.prime = new PrimeCapture(this.store, options.home, identity => this.initializeNativeSpace(identity));
        this.codex = new CodexCapture(this.store, options); this.history = new HistoryService(this.store, options); this.deliveries = new Deliveries(this.store);
        this.searchReader = new CodexSearchReader(this.codex.roots, dataDir);
        migrateUserId(this.store, this.config);
        this.automatic = new AutomaticHistory(this.store, this.history, this.deliveries, options);
        // Only the isolated, explicitly bounded policy can end unresolved work.
        this.expireStalledUploads = options.expireStalledUploads === true;
        if (this.expireStalledUploads) this.deliveries.expireStalled();
        this.spaceAccess = new SpaceAccess(this.store, () => this.personal.execute('space list', {}), scopes => {
            for (const [sessionId] of this.turnRetrievals) {
                const session = this.store.session(sessionId);
                if (!session || scopes.has(session.objectId)) this.turnRetrievals.delete(sessionId);
            }
            this.automatic.bindingChanged();
            this.wake();
            if ([...scopes].some(id => this.store.memory.get(id)?.agentType === 'doubao-work'))
                void this.doubao.configure().catch(error => this.diagnostic(error));
        });
        this.automaticSpace = new AutomaticSpace(this.store, this.cloud, this.automatic, this.spaceAccess, options.home);
        this.store.onUploadQueued = () => { this.liveQueued = true; this.wake(); };
        void this.doubao.configure();
    }
    runtimeHealth() {
        return { ...this.io.snapshot(), captureInbox: this.captureInbox,
            capture: this.lastStorageStatus === 'stopped' ? 'stopped' : this.io.paused || this.io.captureDelayed ? 'degraded' : 'ok',
            upload: this.config.value.paused ? 'paused' : this.uploadThrottle ? 'busy' : this.uploading ? 'sending' : 'idle' };
    }
    runtimeDiagnostics() {
        return { ...this.runtimeHealth(), ...this.io.diagnostics(), pendingReviews: this.pendingReviews };
    }
    private cloudContext(session: Session | undefined, extra: CloudContext = {}): CloudContext {
        const scopeId = extra.scopeId ?? session?.objectId;
        const scope = scopeId ? this.store.memory.get(scopeId) : undefined;
        return { ...(session ? { sessionId: session.id, conversationId: session.currentTurnId, agentType: session.agentType } : {}),
            ...(scope ? { scopeId: scope.id, projectId: scope.projectId, projectName: scope.name, agentType: scope.agentType } : {}), ...extra };
    }
    private deliveryContext(delivery: Record<string, unknown>): CloudContext {
        const batch = this.store.row('SELECT objectId,conversationId FROM batches WHERE id=?', String(delivery.batchId));
        const turns = batch?.conversationId ? [batch.conversationId] : this.store.rows('SELECT DISTINCT t.conversationId FROM batch_traces bt JOIN traces t ON t.id=bt.traceId WHERE bt.batchId=? AND t.conversationId IS NOT NULL', String(delivery.batchId)).map(row => row.conversationId);
        return this.cloudContext(this.store.session(String(delivery.sessionId)), { conversationId: turns.length === 1 ? String(turns[0]) : null,
            scopeId: String(batch?.objectId ?? delivery.objectId), batchId: String(delivery.batchId), spaceId: String(delivery.spaceId), ...(delivery.taskId ? { taskId: String(delivery.taskId) } : {}) });
    }
    close() { void this.stop(); }
    // Freeze dispatch immediately. Keep the store and existing clients alive for
    // registered frame tails and receipts until the HTTP server has drained.
    beginDrain() {
        if (this.background === 'draining') return;
        this.background = 'draining';
        unwatchFile(this.config.path, this.reloadConnection);
        clearTimeout(this.timer); clearInterval(this.backgroundTimer); clearInterval(this.fallbackTimer);
        this.projectNames.close();
        this.io.close();
        this.sharedReadStall.abort();
        void this.searchReader.close();
    }
    stop(drained?: Promise<unknown>, graceful = false): Promise<void> {
        if (this.stopping) return this.stopping;
        this.beginDrain();
        this.closed = true;
        const checking = this.spaceAccess.inFlight;
        this.spaceAccess.close();
        this.kimiCalls.clear();
        this.shellCalls.clear();
        this.grokMcpCalls.clear();
        this.keyedMcpCalls.clear();
        this.turnRetrievals.clear();
        const viewerReader = this.viewerReader;
        const viewerStopped = graceful ? undefined : viewerReader?.terminate();
        this.viewerReader = undefined;
        const release = () => {
            this.cloud.close(); this.personal.close();
            this.doubao.close(); this.history.close(); this.claude.close(); this.cursor.close(); this.copilot.close(); this.prime.close();
            return [this.automatic.close(), this.codex.close()].filter(Boolean);
        };
        const readers = graceful ? [] : release();
        const work = [drained, checking, viewerStopped, this.searchReader.close(), this.sessionRead, this.syncing, ...this.capturing.values(), this.uploading, this.preparing, this.pruning, ...this.overviewLoads.values(), ...this.retrievalWork, ...this.automaticSpace.close(), ...readers].filter(Boolean);
        if (!work.length && !viewerReader && !graceful) { this.store.close(); return this.stopping = Promise.resolve(); }
        return this.stopping = Promise.allSettled(work).then(async () => {
            if (graceful) await Promise.all([viewerReader?.terminate(), ...release()]);
            this.store.close();
        });
    }
    start() {
        if (this.background !== 'idle') return;
        this.refreshAgentConfiguration();
        this.background = 'running';
        this.io.start(this.dataDirectory);
        let canScan = this.io.canScan;
        // Watch the path, including editors that replace the inode by rename.
        watchFile(this.config.path, { interval: 200, persistent: false }, this.reloadConnection);
        this.reloadConnection();
        if (!connectionError(this.config.value)) void this.spaceAccess.refresh();
        // Neither job waits for the other. Host capture can stay busy across multiple ticks.
        this.backgroundTimer = setInterval(() => {
            this.io.tick(this.dataDirectory);
            if (this.io.state === 'stalled') this.sharedReadStall.abort();
            else if (this.sharedReadStall.signal.aborted) this.sharedReadStall = new AbortController();
            if (this.io.probeStalled) for (const fail of this.pendingSearchLookups) fail();
            this.searchReader.tick();
            if (!canScan && this.io.canScan) this.wake();
            canScan = this.io.canScan;
            this.projectNames.refreshIfDue();
            try { this.pollSources(); } catch (error) { this.diagnostic(error); }
        }, 1000);
        const maintain = () => {
            this.pendingReviews = this.deliveries.reviewCount();
            void this.pruneTraces().catch(error => this.diagnostic(error));
            this.wake();
        };
        this.fallbackTimer = setInterval(maintain, 60000);
        this.backgroundTimer.unref(); this.fallbackTimer.unref();
        maintain();
    }
    private diagnostic(error: unknown) { if (!this.closed) this.store.diagnostic(this.error(error)); }
    private wake() {
        if (this.background !== 'running') return;
        this.rerun = true;
        this.schedule(Date.now());
    }
    private backgroundUploadError(error: unknown) {
        this.diagnostic(error);
        this.uploadRetryAt = Date.now() + 1000;
        if (isSqliteBusy(error)) this.schedule(this.uploadRetryAt);
    }
    private schedule(at?: number) {
        if (this.background !== 'running') return;
        if (at === undefined) {
            at = this.deliveries.nextRun(this.uploading ? [] : ['pending']);
            if (at !== undefined && this.uploadThrottle) at = Math.max(at, this.uploadThrottle.until);
        }
        if (this.pendingResult && !this.uploading) at = Date.now();
        if (at === undefined) return;
        at = Math.max(at, this.uploadRetryAt);
        if (at >= this.scheduledAt) return;
        clearTimeout(this.timer); this.scheduledAt = at;
        this.timer = setTimeout(() => {
            this.scheduledAt = Infinity;
            // uploadDue expires queued work itself. A concurrent timer only handles expiry.
            if (this.uploading) {
                try { this.deliveries.expire(); }
                catch (error) { this.backgroundUploadError(error); return; }
            } else {
                this.rerun = false;
                void this.upload().catch(error => this.backgroundUploadError(error)).finally(() => {
                    if (this.closed) return;
                    if (this.rerun || this.historyReady()) this.wake(); else this.schedule();
                });
            }
            if (this.historyReady()) void this.prepareHistory().catch(error => this.backgroundUploadError(error)).finally(() => this.wake());
            this.schedule();
        }, Math.max(0, Math.min(at - Date.now(), 2147483647)));
        this.timer.unref();
    }
    // Explicit synchronization waits for this round. Recurring ticks only dispatch
    // free sources, so a hung read cannot accumulate callbacks from later ticks.
    private async capture(): Promise<void> {
        this.pollSources();
        await Promise.all(this.capturing.values());
    }
    private pollSources() {
        if (this.background === 'draining' || this.io.paused) return;
        this.refreshAgentConfiguration();
        const storage = this.store.captureCapacity();
        if (storage.usedBytes >= trimThreshold && !this.pruning && Date.now() >= this.nextTrimCheck)
            void this.pruneTraces().catch(error=>this.diagnostic(error));
        if (storage.status !== this.lastStorageStatus) {
            process.stderr.write(`[memos-project-memory] capture storage ${storage.status}: database+WAL=${storage.bytes}, available=${storage.availableBytes} bytes\n`);
            if (this.lastStorageStatus === 'stopped' && storage.status !== 'stopped') { this.nextRecovery=0; void this.doubao.configure(); }
            this.lastStorageStatus = storage.status;
        }
        if (storage.status === 'stopped') return;
        const scan = this.io.canScan;
        const refreshTitles = scan && !this.capturing.has('titles') && Date.now() >= this.nextTitleRefresh;
        if (refreshTitles) this.assignmentsDue = true;
        this.poll('capture.inbox', async () => {
            this.captureInbox = await recoverCaptures(this.dataDirectory, this.store.home,
                event => this.recoverTrace(event), error => this.diagnostic(error));
        });
        this.poll('capture.claude-code', () => this.claude.flush());
        this.poll('capture.cursor-cli', () => this.cursor.flush());
        this.poll('capture.copilot-cli', () => this.copilot.flush());
        this.poll('capture.prime-agent', () => this.prime.flush());
        this.poll('capture.codex-cli', async () => {
            // A failed assignment must be retried before the next Codex read,
            // even if the independent title refresh has already finished.
            if (this.assignmentsDue) {
                this.store.syncCodexAssignments();
                this.assignmentsDue = false;
            }
            await this.codex.flush();
        });
        this.poll('capture.workbuddy', () => this.history.flushWorkBuddy());
        if (refreshTitles) this.poll('titles', async () => {
            await this.refreshSessionTitles();
            this.nextTitleRefresh = Date.now() + 30_000;
        });
        if (scan && this.background === 'running' && Date.now() >= this.nextRecovery) {
            this.poll('capture.recovery', async () => {
                await this.history.recoverNative(this.nextRecovery !== 0);
                this.nextRecovery = Date.now() + 60_000;
            });
        } else if (scan && this.background === 'running' && this.history.kimiDue) {
            this.poll('capture.recovery', () => this.history.flushKimi());
        }
    }

    // A polling tick never waits on an earlier tick. Keep a single owner per
    // source until its work really settles, even if another reader is stuck.
    private poll(source: string, read: () => Promise<void>) {
        if (this.capturing.has(source)) return;
        const task = this.io.run(source, read, 'poll').finally(() => {
            this.capturing.delete(source);
            if (this.background === 'running') this.projectNames.refreshIfDue();
        });
        this.capturing.set(source, task);
        void task.catch(error => {
            // A request that never reached a reader retains its cursor for the next tick.
            if (!(error instanceof FileBusy)) this.diagnostic(error);
        });
    }
    async refreshSessionTitles() {
        if (this.closed) return;
        this.doubao.refreshSessionTitles();
        for (const agentType of ['claude-code', 'codex-cli', 'deepseek-harness', 'workbuddy']) {
            const claude = agentType === 'claude-code';
            if (claude && !this.store.memory.configured(agentType)) continue;
            const sessions = this.store.rows('SELECT id,nativeSessionId,cwd,objectId FROM sessions WHERE agentType=?', agentType)
                .filter(row => claude || this.store.memory.forSession({agentType, objectId: String(row.objectId), cwd: String(row.cwd), nativeSessionId: String(row.nativeSessionId)}))
                .map(row => ({id: String(row.id), nativeSessionId: String(row.nativeSessionId), cwd: String(row.cwd), objectId: String(row.objectId)}));
            if (!sessions.length) continue;
            let directory = agentType === 'codex-cli' && this.codex.roots[0] ? dirname(this.codex.roots[0]) : undefined;
            if (claude && this.home) directory = join(this.home, '.claude');
            if (agentType === 'workbuddy') {
                if (!await adapterInstalled(workbuddyProfile, {home:this.home})) continue;
                directory = await workbuddyConfigDir(this.home);
            }
            const titles = agentType === 'codex-cli' ? await this.codex.titles() : await readSessionTitles(agentType, directory, sessions);
            if (this.closed) return;
            if (claude && !this.store.memory.configured(agentType)) continue;
            for (const session of sessions) {
                const title = titles?.get(session.nativeSessionId);
                if (title && (claude || this.store.memory.forSession({agentType, objectId:session.objectId, cwd:session.cwd, nativeSessionId:session.nativeSessionId})))
                    this.store.setSessionTitle(session.id, title.title, title.titleRevision);
            }
        }
    }
    private reloadConnection = () => {
        if (this.background !== 'running') return;
        const previous = connectionIdentity(this.config.value);
        try {
            if (this.config.reloadConnection()) this.connectionChanged(previous);
        } catch {
            // An editor may be midway through a write. Never log JSON containing secrets.
            this.diagnostic(new Error('Could not reload config.json. Check the service URL, API key and JSON format.'));
        }
    };
    configure(value: Parameters<Configuration['update']>[0]) {
        const previous = connectionIdentity(this.config.value);
        const previousUser = this.config.value.uploadUserId;
        const result = this.config.update(value);
        if (previousUser !== this.config.value.uploadUserId) this.turnRetrievals.clear();
        this.connectionChanged(previous);
        return result;
    }
    private connectionChanged(previous: string) {
        if (connectionIdentity(this.config.value) !== previous) {
            this.uploadThrottle = undefined;
            this.spaceAccess.reset();
            if (this.background === 'running' && !connectionError(this.config.value)) void this.spaceAccess.refresh();
            this.retrievalConnectionRevision++;
            this.turnRetrievals.clear();
            const time = new Date().toISOString();
            for (const scope of this.store.memory.all()) {
                this.store.memory.deactivate(scope.id, time);
                if (scope.spaceIds.length && scope.connectionId === connectionIdentity(this.config.value)) this.store.memory.activate(scope.id, time);
            }
            this.store.db.exec('UPDATE sessions SET overview=NULL,overviewDelivered=0');
            this.store.db.exec('UPDATE create_hosts SET overviewDelivered=0');
            void this.doubao.configure();
        }
        this.automatic.bindingChanged();
        this.wake();
    }
    async activation(input: { agentType: string; cwd: string; nativeSessionId?: string; parentNativeSessionId?: string }) {
        if (!input.agentType || !input.cwd || !isAbsolute(input.cwd)) {
            this.store.uploads.report(!input.agentType ? 'agent_missing' : input.cwd ? 'cwd_invalid' : 'cwd_missing',
                {agentType:input.agentType,nativeSessionId:input.nativeSessionId,cwd:input.cwd});
            return false;
        }
        if (!this.store.memory.captureStart(input.agentType)) return false;
        if (input.agentType === 'antigravity-app') return !!input.nativeSessionId && !!this.store.antigravityProjects.session(input.nativeSessionId);
        if (input.agentType === 'codex-cli') return this.codex.activation(input);
        return true;
    }
    state() {
        const state = this.store.state();
        const sessions = state.sessions.filter(session => this.visibleSession(String(session.id)));
        const ids = new Set(sessions.map(session => session.id));
        return { ...state, deliveryCapacity: this.deliveries.queueUsage(), captureCapacity: this.store.captureCapacity(), sessions, batches: state.batches.filter(batch => ids.has(batch.sessionId)), recalls: state.recalls.filter(recall => ids.has(recall.sessionId)), bindings: this.bindingState() };
    }
    private readSessions(): Promise<ReturnType<Store['viewerSessions']>> {
        if (this.closed) return Promise.reject(new Error('Service is closed'));
        if (this.sessionRead) return this.sessionRead;
        const path = this.store.db.location();
        if (!path) return Promise.resolve(this.store.viewerSessions());
        if (!this.viewerReader) {
            const reader = new Worker(new URL('./viewer-reader.ts', import.meta.url), { workerData: { path, home: this.home } });
            this.viewerReader = reader;
            const reset = () => { if (this.viewerReader === reader) this.viewerReader = undefined; };
            // Also handle idle failures, when there is no request-specific listener.
            reader.on('error', reset);
            reader.on('exit', reset);
        }
        const reader = this.viewerReader;
        this.sessionRead = new Promise<ReturnType<Store['viewerSessions']>>((resolve, reject) => {
            const finish = (error?: Error, sessions?: ReturnType<Store['viewerSessions']>) => {
                reader.off('message', onMessage); reader.off('error', onError); reader.off('exit', onExit);
                reader.unref();
                if (error) reject(error); else resolve(sessions!);
            };
            const onMessage = (message: { sessions?: ReturnType<Store['viewerSessions']>; error?: string }) =>
                finish(message.error ? new Error(message.error) : undefined, message.sessions);
            const onError = (error: Error) => finish(error);
            const onExit = (code: number) => finish(new Error(`Viewer reader exited (${code})`));
            reader.once('message', onMessage); reader.once('error', onError); reader.once('exit', onExit);
            reader.ref();
            try { reader.postMessage(null); } catch (error) { finish(error instanceof Error ? error : new Error(String(error))); }
        }).finally(() => { this.sessionRead = undefined; });
        return this.sessionRead;
    }
    private async viewerIndex() {
        this.store.syncAntigravityAssignments();
        this.store.syncCodexAssignments();
        const visible = (await this.readSessions()).filter(s => this.visibleSession(String(s.id)));
        const listed = visible.filter(s => !s.tracesExpired);
        const projects = this.store.viewerProjects().map(({ id, name, root }) => {
            const first = listed.find(session => session.projectId === id);
            return { id, name, root, firstActivityAt: first?.sourceStartedAt ?? first?.createdAt ?? null };
        });
        const bindings = this.store.memory.all(true).filter(scope=>!scope.projectId.startsWith('codex-project:saved:')).map(scope => ({
            id: scope.id, projectId: scope.projectId, name: scope.name, agentType: scope.agentType, spaceIds: scope.spaceIds,
            active: !!scope.enabledAt && scope.spaceIds.length > 0 && !this.store.directoryIssue(scope.projectId)
                && scope.connectionId === connectionIdentity(this.config.value),
        }));
        const sessions = listed.map(s => ({
            id: s.id, nativeSessionId: s.nativeSessionId, projectId: s.projectId, objectId: s.objectId, agentType: s.agentType,
            title: s.title, cwd: s.cwd, createdAt: s.createdAt, updatedAt: s.updatedAt, turnCount: s.turnCount,
            sourceStartedAt: s.sourceStartedAt, lastActivityAt: s.lastActivityAt, sourceKind: s.sourceKind,
        }));
        return { index: { projects, bindings, sessions }, visible };
    }
    async sessionIndex() {
        return (await this.viewerIndex()).index;
    }
    async viewerOverview() {
        // Expiring a local transcript must not change upload queue statistics.
        const { index, visible: all } = await this.viewerIndex();
        const visible = JSON.stringify(all.map(session => session.id));
        const needsAttention = "(status IN ('failed','blocked','processing-failed','expired') OR processingStatus='failed')";
        const where = 'FROM batches WHERE sessionId IN (SELECT value FROM json_each(?))';
        const counts = this.store.row(`SELECT count(*) FILTER (WHERE status='pending' AND uploaded=0) pending,
            count(*) FILTER (WHERE status='pending' AND uploaded=0 AND attempts>0) retrying,
            count(*) FILTER (WHERE status='expired') expired, count(*) FILTER (WHERE status='deferred') deferred,
            count(*) FILTER (WHERE ${needsAttention}) failed ${where}`, visible)!;
        const attention = this.store.rows(`SELECT sessionId,status,error ${where} AND ${needsAttention} ORDER BY createdAt DESC,rowid DESC LIMIT 4`, visible);
        const hidden = new Set(index.bindings.filter(scope => !scope.spaceIds.length).map(scope => scope.id));
        const sessions = index.sessions.filter(session => !hidden.has(String(session.objectId)));
        const recent = sessions.slice().sort((a, b) =>
            String(b.updatedAt).localeCompare(String(a.updatedAt)) || String(a.id).localeCompare(String(b.id))).slice(0, 10);
        const linked = new Set([...recent.map(s => s.id), ...attention.map(b => b.sessionId)]);
        return { ...index, sessions: sessions.filter(s => linked.has(s.id)), recent: recent.map(s => s.id), attention,
            counts: { ...counts, sessions: sessions.length, active: index.bindings.filter(scope => scope.active).length },
            captureCapacity: this.store.captureCapacity(), cloudDiagnosticCount: this.store.row('SELECT count(*) n FROM cloud_diagnostics')!.n };
    }
    bindingState() {
        this.store.syncCodexPrimaryRoots();
        const creating = new Set(this.store.rows("SELECT objectId FROM bindings WHERE spaceId IS NULL AND status='creating'").map(row => row.objectId));
        return this.store.memory.all(true).filter(scope => !scope.projectId.startsWith('codex-project:saved:')
            && (!scope.spaceIds.length || this.store.matchesConnection(scope.connectionId))).map(scope => {
            const configured = this.store.memory.configured(scope.agentType);
            const bindingStatus = scope.spaceIds.length ? 'bound'
                : creating.has(scope.id) || this.automaticSpace.isCreating(scope.agentType === 'antigravity-app' ? scope.projectId : scope.root || scope.projectId) ? 'creating' : 'unbound';
            const issue = this.store.directoryIssue(scope.projectId);
            return { ...scope, ...(issue ? { bindingUnavailable:issue } : {}), bindingStatus, configured, active: !issue && configured && !!scope.enabledAt && scope.spaceIds.length > 0
                && scope.connectionId === connectionIdentity(this.config.value) };
        });
    }
    async sessionPage(projectId: string | null, page: number, size: number) {
        if (projectId && !this.store.row('SELECT id FROM projects WHERE id=?', projectId)) return undefined;
        const sessions = (await this.readSessions()).filter(session =>
            !session.tracesExpired && (projectId ? session.projectId === projectId : !session.projectId) && this.visibleSession(String(session.id)));
        return { projectId, sessions: sessions.slice((page - 1) * size, page * size), total: sessions.length, page, size };
    }
    markContextDelivered(input: { sessionId?: unknown; agentType?: unknown; nativeSessionId?: unknown }) {
        const session = this.store.session(String(input.sessionId ?? ''));
        if (session && this.store.memory.forSession(session)) {
            this.store.markContextDelivered(session.id);
        } else if (typeof input.agentType === 'string' && typeof input.nativeSessionId === 'string') {
            const host = this.store.row('SELECT cwd FROM create_hosts WHERE agentType=? AND nativeSessionId=?', input.agentType, input.nativeSessionId);
            if (host && this.store.memory.resolve(input.agentType, String(host.cwd), true, input.nativeSessionId))
                this.store.markHostContextDelivered(input.agentType, input.nativeSessionId);
        }
    }
    visibleSession(id: string) {
        const session = this.store.session(id);
        return !!session && (!!this.store.row('SELECT 1 FROM traces WHERE sessionId=? LIMIT 1', id) || !!this.store.binding(session.objectId)
            || !!this.store.row('SELECT 1 FROM capture_windows WHERE scopeId=? LIMIT 1', session.objectId)
            || !!this.store.row('SELECT 1 FROM batches WHERE sessionId=? AND uploaded=1 LIMIT 1', id));
    }
    private refreshAgentConfiguration() {
        const time = new Date().toISOString();
        for (const scope of this.store.memory.all()) {
            const configured = this.store.memory.configured(scope.agentType);
            const open = this.store.row('SELECT id FROM capture_windows WHERE scopeId=? AND endedAt IS NULL', scope.id);
            if (!configured) {
                if (open) this.store.memory.deactivate(scope.id, time);
                for (const delivery of this.store.rows(`SELECT d.* FROM batch_deliveries d JOIN batches b ON b.id=d.batchId
                    WHERE b.objectId=? AND d.status='pending'`, scope.id)) {
                    this.deliveries.update(delivery, { status: 'cancelled', error: 'Agent 接入已断开' });
                }
                this.store.db.prepare("UPDATE auto_history_jobs SET phase='cancelled',error='Agent 接入已断开' WHERE scopeId=? AND phase IN ('scan','upload')").run(scope.id);
            } else if (!open && scope.spaceIds.length && this.store.matchesConnection(scope.connectionId)) {
                this.store.memory.activate(scope.id, time);
                this.store.db.prepare('UPDATE bindings SET captureStartsAt=? WHERE objectId=?').run(time, scope.id);
            }
        }
        this.automatic.bindingChanged();
    }
    async changeAdapter(id: string, uninstall: boolean, skillDirectory?: string) {
        const result = await (uninstall ? uninstallAdapter : installAdapter)(id, { home: this.home, skillDirectory });
        this.projectNames.invalidate(id);
        if (id === 'codex-cli') this.authorization = undefined;
        if (uninstall) this.store.db.prepare('UPDATE agent_capture_periods SET endedAt=? WHERE agentType=? AND endedAt IS NULL').run(new Date().toISOString(),id);
        else this.store.memory.captureStart(id);
        this.refreshAgentConfiguration();
        if (id === 'doubao-work') await this.doubao.configure();
        if (id === 'codex-cli' && !uninstall) return { ...result, authorization: await this.codexAuthorization() };
        return result;
    }
    codexAuthorization() {
        // A timed-out caller must not start another lookup while the original read is pending.
        if (this.authorization) {
            this.io.coalesced++;
            return this.authorization;
        }
        const result: ReturnType<typeof codexAuthorization.check> = withDeadline(Date.now() + 3500, () =>
            this.io.run('authorization', () => codexAuthorization.check({ home: this.home }))
                .then(value => this.authorization === result ? value : { status: 'unknown' as const })
                .finally(() => { if (this.authorization === result) this.authorization = undefined; })
        ).catch(() => ({ status: 'unknown' as const }));
        this.authorization = result;
        return result;
    }
    installedAdapters() { return listInstalledAgents({ home: this.home }); }
    async projects(agentType: string, refresh = false) {
        const agent = profiles.find(profile => profile.agentId === agentType);
        if (!agent || !await adapterInstalled(agent, { home: this.home })) return [];
        const catalog: Project[] | undefined = agentType === 'antigravity-app'
            ? this.store.antigravityProjects.list().map(project => ({ name: project.name, root: project.root, hostProjectId: project.id }))
            : await this.projectNames.catalog(agentType, refresh);
        const candidates = catalog ?? [];
        if (!catalog && agentType !== 'codex-cli') {
            let loading = this.directoryLoads.get(agentType);
            if (loading) this.io.coalesced++;
            else {
                loading = this.io.run('projects', () => discoverProjects(agentType, { home: this.home, claudeHeaders: this.claudeHeaders })).finally(() => this.directoryLoads.delete(agentType));
                this.directoryLoads.set(agentType, loading);
            }
            candidates.push(...await loading);
            const seen = new Set(candidates.map(project => project.root));
            const add = (row: { root: unknown; name: unknown }) => {
                const root = String(row.root);
                if (seen.has(root) || agentType === 'workbuddy' && isWorkBuddyTemporaryDirectory(root)) return;
                seen.add(root);
                candidates.push({ name: String(row.name), root });
            };
            for (const session of this.store.rows('SELECT s.cwd,t.name FROM sessions s JOIN tasks t ON t.id=s.taskId WHERE s.agentType=? ORDER BY s.createdAt DESC', agentType))
                add({ name: session.name, root: session.cwd });
            for (const project of this.store.rows('SELECT p.name,p.root FROM projects p JOIN project_agents a ON a.projectId=p.id WHERE a.agentType=? ORDER BY p.createdAt', agentType))
                add({ name: project.name, root: project.root });
        }
        if (agentType === 'codex-cli') this.store.syncCodexPrimaryRoots();
        const projects = new Map<string, Project & { id?: string; spaceIds?: string[]; bindingStatus?: string }>();
        const scopes = new Map(this.store.memory.all(true).filter(scope => scope.agentType === agentType).map(scope => [scope.projectId, scope]));

        for (const candidate of candidates) {
            if (agentType === 'codex-cli' && candidate.hostProjectId && !candidate.root) {
                projects.set(candidate.hostProjectId,{...candidate,bindingUnavailable:'no-directory'});
                continue;
            }
            let root = candidate.root ? resolve(candidate.root) : '';
            let project;
            try {
                if (!candidate.workspaceFile && !candidate.bindingUnavailable) {
                    if (candidate.hostProjectId)
                        project = agentType === 'antigravity-app'
                            ? {id:sidebarKey(agentType,candidate.hostProjectId),root}
                            : this.store.registeredCodexProject({id:candidate.hostProjectId,name:candidate.name,root});
                    else if (root) project = this.store.projectForDirectory(root);
                    if (project) root = project.root;
                }
            } catch (error) {
                if (!(error instanceof DirectoryConflict)) throw error;
                projects.set(candidate.hostProjectId ?? candidate.workspaceKey ?? root,{ ...candidate, bindingUnavailable:error.issue });
                continue;
            }
            // A registered directory can be reached through more than one native path.
            if (agentType === 'claude-code') {
                const previous = projects.get(root)?.claudeSources;
                if (previous?.length) candidate.claudeSources = [...new Set([...previous, ...(candidate.claudeSources ?? [])])];
            }
            const scope = project && scopes.get(String(project.id));
            const name = (catalog && candidate.name) || scope?.name || candidate.name || basename(root) || root;
            const binding = (scope && this.store.binding(scope.id)) ?? (!candidate.workspaceFile && !candidate.bindingUnavailable
                ? this.store.memory.directoryBinding(project ?? {root}) : undefined);
            const foreign = binding?.spaceIds.length && !this.store.matchesConnection(binding.connectionId);
            projects.set(candidate.hostProjectId ?? candidate.workspaceKey ?? root, { ...candidate, name, root, ...(project ? { id: String(project.id) } : {}), ...(foreign ? { bindingStatus: 'other-connection' } : binding ? { spaceIds: binding.spaceIds, bindingStatus: binding.status } : {}) });
        }
        const result = [...projects.values()];
        return catalog ? result : result.sort((a, b) => a.root.localeCompare(b.root));
    }
    async bindProject(input: { name?: string; root?: string; spaceId?: string; spaceName?: string; agentType?: string; hostProjectId?: string; workspaceKey?: string; domain?: string }, contextToken?: string) {
        const requestedRoot = typeof input.root === 'string' ? input.root.trim() : '';
        const agentType = typeof input.agentType === 'string' ? input.agentType.trim() : '';
        const host = sidebarAgent(agentType) && contextToken ? this.store.creation.get(contextToken) : undefined;
        const native = host ? this.store.sidebarForSession(agentType,host.nativeSessionId)
            : sidebarAgent(agentType) && typeof input.hostProjectId === 'string' ? this.store.sidebarCatalog(agentType)?.project(input.hostProjectId) : undefined;
        if (agentType === 'antigravity-app' && (!native || native.id !== input.hostProjectId)) throw new Error('Select an Antigravity project');
        if (agentType === 'codex-cli' && (!native || native.id !== input.hostProjectId)) throw new Error('Select a ChatGPT project');
        if (native && agentType === 'codex-cli' && !native.root) throw new Error('Choose a project with a primary directory');
        if (agentType === 'grok-build' && requestedRoot.endsWith('.code-workspace'))
            throw new Error('Select a single-folder workspace in Grok Build');
        if ((!contextToken && integrations.has(agentType)) ||
            (typeof input.workspaceKey === 'string' && ['grok-build', 'doubao-work', 'opencode-v1', 'opencode-v2'].includes(agentType))) {
            const catalog = await discoverProjectCatalog(agentType, { home: this.home });
            const workspace = catalog?.find(project => project.workspaceKey === input.workspaceKey);
            if (!workspace || workspace.workspaceFile || workspace.bindingUnavailable || workspace.root !== requestedRoot)
                throw new Error('Choose a project or workspace with a verified working directory');
        }
        const registered = native ? agentType === 'antigravity-app' ? {id:sidebarKey(agentType,native.id),root:native.root}
            : this.store.registeredCodexProject(native)
            : isAbsolute(requestedRoot) ? this.store.projectForDirectory(requestedRoot) : undefined;
        const root = registered?.root ?? native?.root ?? requestedRoot;
        if (native && !contextToken && requestedRoot && requestedRoot !== root && requestedRoot !== native.root)
            throw new Error('The primary directory changed. Refresh the project and try again.');
        const name = native?.name ?? (typeof input.name === 'string' ? input.name.trim() : '');
        const projectKey = native ? sidebarKey(agentType, native.id) : undefined;
        const creating = Object.hasOwn(input, 'spaceName');
        if (creating && Object.hasOwn(input, 'spaceId'))
            throw new Error('Provide either a Space name or a Space ID');
        if ((!native && (!root || !isAbsolute(root))) || !agentType
            || (creating ? input.spaceName !== undefined && typeof input.spaceName !== 'string' : typeof input.spaceId !== 'string' || !input.spaceId.trim())
            || (input.name !== undefined && typeof input.name !== 'string'))
            throw new Error('Select an Agent and project and provide a valid Space name or ID');
        const value = creating ? input.spaceName?.trim() || (native ? name : basename(resolve(root)) || root) : input.spaceId!.trim();
        if (creating && input.domain !== undefined && (typeof input.domain !== 'string' || Array.from(input.domain.trim()).length > 24))
            throw new Error('Domain must be a string of at most 24 characters');
        const baseUrl = this.config.value.baseUrl, connectionId = connectionIdentity(this.config.value), revision = this.config.revision;
        const directory = registered ?? {root};
        const known = this.store.memory.directory(directory).find(scope => scope.agentType === agentType
            && (!projectKey || scope.projectId === projectKey));
        const binding = (known && this.store.binding(known.id)) ?? this.store.memory.directoryBinding(directory);
        if (binding && binding.connectionId !== connectionId && binding.status !== 'unbound')
            throw new Error('A binding cannot switch cloud connections');
        if (binding?.status === 'creating' || this.automaticSpace.isCreating(agentType === 'antigravity-app' ? projectKey! : root || projectKey!))
            throw Object.assign(new Error(creatingSpace), { uncertain: false });
        if (binding && binding.spaceIds.length >= 20 && (creating || !binding.spaceIds.includes(value.trim())))
            throw new Error('A project cannot bind more than 20 Spaces');
        let spaceId: string | undefined;
        let spaceName = '';
        const finishCreation = creating ? this.automaticSpace.startManualCreation(agentType === 'antigravity-app' ? projectKey! : root || projectKey!) : undefined;
        try {
            if (creating) {
                const context = this.cloudContext(undefined, { agentType, projectName: name || basename(root), ...(known ? { scopeId: known.id, projectId: known.projectId } : {}) });
                const space = await this.cloud.call<{ space_id: string; space_name?: string }>('create/space', { space_name: value }, context);
                spaceId = space?.space_id?.trim();
                if (!spaceId) throw new Error('Creation response lacks a valid Space ID; check the cloud outcome before creating again');
                if (this.config.revision !== revision) throw new Error('The cloud connection changed; rebind the project');
                spaceName = space.space_name || value.trim();
                this.spaceAccess.created(spaceId, spaceName);
            } else {
                spaceId = value.trim();
                await this.spaceAccess.require(spaceId);
            }
            const current = contextToken ? await this.projectContext(contextToken) : undefined;
            if (native && agentType === 'antigravity-app') {
                const verified = this.store.antigravityProjects.project(native.id);
                if (!verified || verified.root !== native.root || verified.name !== native.name)
                    throw new Error('Sidebar project changed; refresh the project list');
            } else if (native && !('cli' in native && native.cli) && this.store.codexProjects.project(native.id)?.root !== native.root)
                throw new Error('The primary directory changed. Refresh the project and try again.');
            if (contextToken && (!current || native && this.store.sidebarForSession(agentType,current.nativeSessionId)?.id !== native.id))
                throw new Error('The current user turn ended or project identity changed');
            if (this.config.revision !== revision)
                throw new Error('The cloud connection changed; rebind the project');
            const discoveredName = (agentType === 'doubao-work' || agentType === 'qwenwork-cn') && this.projectNames.cachedName(agentType, resolve(root));
            const target = spaceId;
            const project = this.automatic.bind(known?.id ?? binding?.objectId, target, () => {
                const result = this.store.bindProject(discoveredName || name || basename(root) || root,
                    root, target, baseUrl, agentType, spaceName, !!contextToken, native);
                const trigger = creating && contextToken ? this.store.creation.get(contextToken) : undefined;
                if (trigger) this.store.creation.grantCreation(result.scopeId,target,trigger.nativeSessionId,trigger.nativeTurnId);
                return result;
            });
            if (!creating) spaceName = this.store.spaces(project.scopeId).find(space => space.spaceId === target)?.name ?? '';
            this.wake();
            if (this.store.memory.directory(project).some(peer => peer.agentType === 'doubao-work')) await this.doubao.configure();
            if (creating) await this.refreshOverview(project.scopeId, spaceId);
            const host = contextToken ? await this.projectContext(contextToken) : undefined;
            const overview = contextToken && (!host || this.store.revokedSession(host.agentType, host.nativeSessionId))
                ? null : this.cachedOverview(project.scopeId);
            return { ...project, spaceId, spaceName, overview };
        } catch (error) {
            if (creating && spaceId)
                throw Object.assign(new Error(`Space was created but binding failed: ${this.error(error)}`), { spaceId });
            if (creating) {
                if (object(error).uncertain === false)
                    throw Object.assign(new Error(`Space creation failed. Try again later or bind an existing Space. ${this.error(error)}`), { uncertain: false });
                throw new Error(`${unknownSpaceCreation} ${this.error(error)}`);
            }
            throw error;
        } finally {
            finishCreation?.();
        }
    }
    async createContext(request: CreationIdentity & RequestBudget, search?: SearchIdentity) {
        const { deadlineAt, signal, ...identity } = request;
        let input: CreationIdentity = identity;
        throwIfExpired(deadlineAt);
        const empty = { createContext: '', mcpContext: '' };
        if (this.closed || input.agentType === 'doubao-work') return empty;
        if (input.agentType === 'antigravity-app') {
            const project = this.store.antigravityProjects.session(input.nativeSessionId);
            if (!project) return empty;
            input = { ...input, cwd: project.root || input.cwd };
        }
        if (input.agentType === 'codex-cli') {
            const cwd = typeof input.nativeSessionId === 'string' && (search
                ? await this.searchReader.sessionDirectory(input.nativeSessionId, search.signal)
                : await this.codex.sessionDirectory(input.nativeSessionId));
            if (!cwd || this.closed) return empty;
            const startedAt = !this.store.memory.resolve(input.agentType, cwd, false, input.nativeSessionId) && ['session-start', 'turn-start'].includes(input.event)
                ? search ? await this.searchReader.initializationStart(input.nativeSessionId, input.nativeTurnId, search.signal)
                    : await this.codex.initializationStart(input.nativeSessionId, input.nativeTurnId)
                : undefined;
            input = { ...input, cwd, ...(startedAt ? { createdAt: startedAt } : {}) };
        }
        if (this.closed) return empty;
        search?.check();
        const context = this.store.creation.observe(input);
        // A late Stop must not revoke a newer turn. Follow the accepted lifecycle in storage.
        if (['turn-start', 'turn-end', 'session-end'].includes(input.event)) {
            const currentTurn = () => this.store.row(
                'SELECT nativeTurnId FROM create_contexts WHERE agentType=? AND nativeSessionId=? AND current=1 AND endedAt IS NULL',
                input.agentType, input.nativeSessionId)?.nativeTurnId;
            if (input.agentType === 'kimi-code') this.kimiCalls.reconcile(input.nativeSessionId, currentTurn());
            else for (const calls of [this.shellCalls, this.grokMcpCalls, this.keyedMcpCalls])
                calls.reconcile(input.agentType, input.nativeSessionId, currentTurn);
        }
        // A search may stop waiting for initialization, but may not cancel a shared creation or write.
        if (search) await this.awaitSharedRead(search, () => this.initializeNativeSpace(input));
        else await this.initializeNativeSpace(input, { deadlineAt, signal });
        throwIfExpired(deadlineAt);
        if (this.closed || !context.createContext || !(input.nativeTurnId ?? input.turnKey)
            || !['turn-start','trace-available'].includes(input.event)) return empty;
        const mcpContext = this.mcpToken(context.createContext);
        return mcpContext ? { ...context, mcpContext } : empty;
    }
    private readonly observedSessions = new Set<string>();
    private async initializeNativeSpace(identity: CreationIdentity, budget: RequestBudget = {}) {
        if (this.closed) return;
        const key = JSON.stringify([identity.agentType, identity.nativeSessionId]);
        if (identity.event === 'session-end') this.observedSessions.delete(key);
        if (identity.event === 'session-start' || (identity.event === 'turn-start' && !this.observedSessions.has(key))) {
            this.observedSessions.add(key);
            // Some native hosts only report their first turn. The Server's
            // initial check already covers sessions restored after a restart.
            if (this.background === 'running' || identity.event === 'session-start') void this.spaceAccess.check();
        }
        await this.automaticSpace.ensure(identity, budget);
        this.wake();
    }
    async create(input: { context?: unknown; name?: unknown; domain?: unknown }): Promise<CreateResult> {
        const fail = (status: CreateResult['status'], message: string, spaceId?: string): CreateResult => ({ ok: false, status, data: null, error: { message, ...(spaceId ? { spaceId } : {}) } });
        if (input.name !== undefined && typeof input.name !== 'string'
            || input.domain !== undefined && (typeof input.domain !== 'string' || Array.from(input.domain.trim()).length > 24)
            || Object.keys(input).some(key => !['context', 'name', 'domain'].includes(key)))
            return fail('INVALID_INPUT', 'Name and domain must be strings, with domain at most 24 characters; the current session determines the project');
        const verified = await this.projectContext(input.context);
        // Read idempotency state after asynchronous host validation, including concurrent requests.
        const context = verified && this.store.creation.get(verified.token);
        if (!context) return fail('CONTEXT_MISSING', 'Valid current-session creation context is missing');
        const { root, name, hostProjectId } = this.dialogProject(context);
        if (sidebarAgent(context.agentType) && !hostProjectId) return fail('CONTEXT_MISSING', 'This session does not belong to a sidebar project');
        const spaceName = (input.name as string | undefined)?.trim() || (hostProjectId ? name : basename(resolve(root)) || root);
        const request = JSON.stringify({ name: spaceName });
        // Earlier receipts also stored domain, which is no longer part of the cloud request.
        if (context.request && JSON.parse(context.request).name !== spaceName) return fail('CONTEXT_MISSING', 'A creation request was already submitted this turn; do not create again');
        if (context.result) {
            const result = JSON.parse(context.result) as CreateResult;
            if (!result.data) return result;
            const scope = this.store.memory.get(result.data.scopeId);
            const bound = scope?.connectionId === connectionIdentity(this.config.value) && scope.spaceIds.includes(result.data.spaceId);
            return { ...result, data: { ...result.data, overview: bound && !this.store.revokedSession(context.agentType, context.nativeSessionId)
                ? this.cachedOverview(result.data.scopeId) : null } };
        }
        const running = this.creations.get(context.token);
        if (running) return running;
        if (context.state !== 'ready') return fail('CREATE_UNCERTAIN', unknownSpaceCreation);
        if (connectionError(this.config.value)) return fail('UNAVAILABLE', connectionError(this.config.value)!);
        this.store.db.prepare("UPDATE create_contexts SET state='creating',request=? WHERE token=? AND state='ready'").run(request, context.token);
        const work = (async (): Promise<CreateResult> => {
            let result: CreateResult;
            try {
                const project = await this.bindProject({ root, name, hostProjectId, agentType: context.agentType, spaceName }, context.token);
                result = { ok: true, status: 'CREATED', data: { spaceId: project.spaceId, spaceName: project.spaceName, root: project.root,
                    agentType: context.agentType, projectId: project.id, scopeId: project.scopeId, uploadStartsNextTurn: false, overview: project.overview }, error: null };
                if (project.overview !== null) this.store.markHostContextDelivered(context.agentType, context.nativeSessionId);
            } catch (error) {
                const spaceId = error instanceof Error && 'spaceId' in error && typeof error.spaceId === 'string' ? error.spaceId : undefined;
                result = fail(spaceId ? 'BINDING_FAILED' : object(error).uncertain === false ? 'UNAVAILABLE' : 'CREATE_UNCERTAIN', this.error(error), spaceId);
            }
            // Replays read the overview from the current bindings.
            const receipt = result.data ? { ...result, data: { ...result.data, overview: null } } : result;
            this.store.db.prepare('UPDATE create_contexts SET state=?,result=? WHERE token=?').run(result.status, JSON.stringify(receipt), context.token);
            return result;
        })();
        this.creations.set(context.token, work);
        try { return await work; } finally { this.creations.delete(context.token); }
    }
    // The row locator is not a credential. Authenticate it against the private turn token and installation key.
    private mcpToken(token: string) {
        const row = token && this.store.row('SELECT rowid AS id FROM create_contexts WHERE token=? AND current=1 AND endedAt IS NULL', token);
        if (!row) return '';
        const prefix = 'mcp.' + row.id + '.';
        return prefix + createHmac('sha256', this.config.value.installationId).update(prefix + token).digest('hex');
    }
    private mcpOwner(context: unknown) {
        if (typeof context !== 'string') return;
        const match = /^mcp\.([1-9][0-9]{0,18})\.[0-9a-f]{64}$/.exec(context);
        if (!match) return;
        const row = this.store.row('SELECT token FROM create_contexts WHERE rowid=? AND current=1 AND endedAt IS NULL', match[1]!);
        if (!row) return;
        const token = String(row.token), expected = this.mcpToken(token);
        if (expected.length === context.length && timingSafeEqual(Buffer.from(expected), Buffer.from(context))) return token;
    }
    async mcpContext(context: unknown, search?: SearchIdentity) {
        const token = this.mcpOwner(context);
        return token ? this.projectContext(token, search) : undefined;
    }
    async bindMcpContext(input: Parameters<PluginService['bindContext']>[0], search?: SearchIdentity) {
        if (!input || typeof input !== 'object' || Array.isArray(input) || input.agentType === 'doubao-work') return { context: '' };
        const verified = await this.bindContext('context' in input ? { ...input, context: this.mcpOwner(input.context) } : input, search);
        if (!verified.context && typeof input.context === 'string' && input.context)
            return { context: '', code: this.contextFailure(input.context, 'mcp') };
        return { context: this.mcpToken(verified.context) };
    }
    contextFailure(context: unknown, channel: 'cli' | 'mcp') {
        if (typeof context !== 'string' || !context) return 'CONTEXT_MISSING';
        if (channel === 'mcp' ? !context.startsWith('mcp.') || this.mcpOwner(context)
            : context.startsWith('mcp.') || this.store.creation.get(context)) return 'CONTEXT_MISMATCH';
        return 'CONTEXT_EXPIRED';
    }
    async bindContext(input: { agentType?: unknown; nativeSessionId?: unknown; nativeTurnId?: unknown; context?: unknown; answerId?: unknown }, search?: SearchIdentity): Promise<{context: string; code?: string}> {
        const missing = { context: '' };
        if (!input || typeof input !== 'object' || Array.isArray(input)
            || Object.keys(input).some(key => !['agentType', 'nativeSessionId', 'nativeTurnId', 'context', 'answerId'].includes(key))) return missing;
        for (const key of ['agentType', 'nativeSessionId', 'nativeTurnId', 'context'] as const)
            if (key in input && (typeof input[key] !== 'string' || !(input[key] as string).trim())) return missing;
        if ('context' in input) {
            const identity = await this.projectContext(input.context, search);
            if (!identity || input.agentType !== undefined && input.agentType !== identity.agentType
                || input.nativeSessionId !== undefined && input.nativeSessionId !== identity.nativeSessionId
                || input.nativeTurnId !== undefined && input.nativeTurnId !== identity.nativeTurnId
                || 'answerId' in input && (identity.agentType !== 'doubao-work' || input.answerId !== identity.nativeAnswerId)) return { ...missing, code: this.contextFailure(input.context, 'cli') };
            return { context: identity.token };
        }
        if (typeof input.agentType !== 'string' || typeof input.nativeSessionId !== 'string') return missing;
        if (input.agentType === 'doubao-work') {
            if ('nativeTurnId' in input) return missing;
            return { context: await this.doubao.bindContext(input.nativeSessionId, input.answerId) };
        }
        if ('answerId' in input || typeof input.nativeTurnId !== 'string') return missing;
        if (input.agentType === 'codex-cli') return this.codexToolContext(input.nativeSessionId, input.nativeTurnId, search);
        const current = this.store.row('SELECT token FROM create_contexts WHERE agentType=? AND nativeSessionId=? AND nativeTurnId=? AND current=1', input.agentType, input.nativeSessionId, input.nativeTurnId);
        const identity = current && await this.projectContext(current.token);
        return identity ? { context: identity.token } : missing;
    }
    private awaitSharedRead<T>(search: SearchIdentity, read: () => Promise<T>) {
        if (this.io.state === 'stalled') throw new FileBusy(true);
        return search.wait(read, this.sharedReadStall.signal);
    }
    private async refreshSearchTurn(search: SearchIdentity, session: string, turn: string) {
        // Capture owns the write. Join an existing scan and recheck before starting another.
        while (this.codex.pendingFlush) {
            const pending = this.codex.pendingFlush;
            await this.awaitSharedRead(search, () => pending);
            if (this.store.contextForCodex(session, turn)) return;
        }
        await this.awaitSharedRead(search, () => this.codex.flush(true));
    }
    private async codexToolContext(nativeSessionId: string, nativeTurnId: string, search?: SearchIdentity) {
        // Rollout writes may trail the native tool callback. Never reserve an
        // unknown turn or borrow the current session when exact evidence is absent.
        for (let attempt = 0; attempt < 30 && !this.closed; attempt++) {
            search?.check();
            const source = search ? await this.searchReader.toolTurn(nativeSessionId, nativeTurnId, search.signal)
                : await this.codex.toolTurn(nativeSessionId, nativeTurnId);
            search?.check();
            if (source) {
                // The rollout just proved this exact turn is live. A mapped, still-current
                // token needs no new capture pass or project initialization for every command.
                const mapped = this.store.contextForCodex(nativeSessionId, nativeTurnId);
                if (mapped && this.store.session(mapped.sessionId)?.currentTurnId === mapped.conversationId) {
                    const row = this.store.row('SELECT token FROM create_contexts WHERE agentType=? AND nativeSessionId=? AND nativeTurnId=? AND current=1 AND endedAt IS NULL',
                        'codex-cli', nativeSessionId, nativeTurnId);
                    const current = row && this.store.creation.get(String(row.token));
                    if (current && this.store.memory.configured('codex-cli')) return { context: current.token };
                }
                if (search) await this.refreshSearchTurn(search, nativeSessionId, nativeTurnId);
                else await this.codex.flush(true);
                search?.check();
                const known = this.store.contextForCodex(nativeSessionId, nativeTurnId);
                if (known && (this.store.session(known.sessionId)?.currentTurnId !== known.conversationId
                    || this.store.row('SELECT completedAt FROM turns WHERE id=?', known.conversationId)?.completedAt)) return { context: '' };
                const receipt = await this.createContext({ agentType: 'codex-cli', nativeSessionId, nativeTurnId,
                    cwd: source.cwd, event: 'turn-start', createdAt: source.startedAt }, search);
                const identity = receipt.createContext && await this.projectContext(receipt.createContext, search);
                return { context: identity ? identity.token : '' };
            }
            if (attempt < 29) await (search ? search.wait(() => delay(60)) : delay(60));
        }
        return { context: '' };
    }
    async projectContext(token: unknown, search?: SearchIdentity) {
        if (typeof token !== 'string') return;
        const identity = this.store.creation.get(token);
        if (identity && !this.store.memory.configured(identity.agentType)) return;
        if (identity?.agentType === 'codex-cli') {
            const turn = search ? await search.wait(() => this.searchReader.toolTurn(identity.nativeSessionId, identity.nativeTurnId, search.signal))
                : await this.codex.toolTurn(identity.nativeSessionId, identity.nativeTurnId);
            if (!turn) return;
            // Another request can advance or close the token during source IO.
            const current = this.store.creation.get(token);
            if (!current) return;
            try { this.store.observeDirectory(current.agentType,current.cwd,current.nativeSessionId); }
            catch (error) { if (error instanceof DirectoryConflict) return; throw error; }
            return current;
        }
        if (identity?.agentType !== 'doubao-work') return identity;
        if (await this.doubao.verifies(identity)) return this.store.creation.get(token);
    }
    private dialogProject(context: CreationContext): { root: string; name: string; hostProjectId?: string } {
        if (sidebarAgent(context.agentType)) {
            const project = this.store.sidebarForSession(context.agentType, context.nativeSessionId);
            return project ? { root: project.root, name: project.name, hostProjectId: project.id } : { root: context.cwd, name: '' };
        }
        const root = resolve(context.cwd);
        const project = this.store.projectForDirectory(root);
        return { root:project?.root ?? root, name: String(project?.name ?? basename(root)) };
    }
    async bindDialog(input: { context?: unknown; spaceId?: unknown }): Promise<BindResult> {
        const fail = (status: BindResult['status'], message: string): BindResult => ({ ok: false, status, data: null, error: { message } });
        if (typeof input.spaceId !== 'string' || !input.spaceId.trim()
            || Object.keys(input).some(key => !['context', 'spaceId'].includes(key)))
            return fail('INVALID_INPUT', 'Provide a Space ID; the current session determines the project and Agent');
        const context = await this.projectContext(input.context);
        if (!context) return fail('CONTEXT_MISSING', 'Valid current-session binding identity is missing');
        const spaceId = input.spaceId.trim();
        const { root, name, hostProjectId } = this.dialogProject(context);
        if (sidebarAgent(context.agentType) && !hostProjectId) return fail('CONTEXT_MISSING', 'This session does not belong to a sidebar project');
        const scope = this.store.memory.resolve(context.agentType,root,false,context.nativeSessionId);
        const binding = scope && this.store.binding(scope.id);
        if (binding && binding.connectionId !== connectionIdentity(this.config.value) && binding.status !== 'unbound')
            return fail('UNAVAILABLE', 'A binding cannot switch cloud connections');
        if (scope && binding?.spaceIds.includes(spaceId)) {
            try { await this.spaceAccess.require(spaceId); }
            catch (error) { return fail('UNAVAILABLE', this.error(error)); }
            if (!await this.projectContext(input.context) || hostProjectId && this.store.sidebarForSession(context.agentType, context.nativeSessionId)?.id !== hostProjectId
                || !this.store.binding(scope.id)?.spaceIds.includes(spaceId))
                return fail('CONTEXT_MISSING', 'Project binding or session changed');
            const space = this.store.spaces(scope.id).find(item => item.spaceId === spaceId);
            const overview = this.store.revokedSession(context.agentType, context.nativeSessionId) ? null : this.cachedOverview(scope.id);
            if (overview !== null) this.store.markHostContextDelivered(context.agentType, context.nativeSessionId);
            return { ok: true, status: 'ALREADY_BOUND', data: { spaceId, spaceName: space?.name ?? '', root,
                agentType: context.agentType, projectId: scope.projectId, scopeId: scope.id, uploadStartsNextTurn: true, overview }, error: null };
        }
        try {
            const project = await this.bindProject({ root, name, hostProjectId, agentType: context.agentType, spaceId }, context.token);
            if (project.overview !== null) this.store.markHostContextDelivered(context.agentType, context.nativeSessionId);
            return { ok: true, status: 'BOUND', data: { spaceId: project.spaceId, spaceName: project.spaceName, root: project.root,
                agentType: context.agentType, projectId: project.id, scopeId: project.scopeId, uploadStartsNextTurn: true, overview: project.overview }, error: null };
        } catch (error) {
            return fail('UNAVAILABLE', this.error(error));
        }
    }
    async listSpaces(input: Record<string, unknown>, hostContext?: unknown) {
        if (Object.keys(input).some(key => key !== 'scope') || !['account', 'project'].includes(String(input.scope)))
            return { ok: false, status: 'INVALID_INPUT', data: null, error: { message: 'scope must be account or project' } };
        if (input.scope === 'account') {
            const result = await personalMemory(this, { command: 'space list', input: {}, ...(hostContext !== undefined ? { context: hostContext } : {}) });
            return { ...result, scope: 'account' };
        }
        const result = await this.projectSpacesDialog({ context: hostContext });
        return { ...result, scope: 'project', data: result.data ? { root: result.data.root, spaces: result.data.spaces,
            ...(result.data.notice ? { notice: result.data.notice } : {}) } : null };
    }
    async projectSpacesDialog(input: { context?: unknown }): Promise<SpacesResult> {
        const fail = (status: SpacesResult['status'], message: string): SpacesResult => ({ ok: false, status, data: null, error: { message } });
        if (Object.keys(input).some(key => key !== 'context'))
            return fail('INVALID_INPUT', 'Listing requires no arguments; the current session determines the project and Agent');
        const context = await this.projectContext(input.context);
        if (!context) return fail('CONTEXT_MISSING', 'Valid current-session identity is missing');
        const { agentType, root, spaces, projectKey, creating } = this.localProjectSpaces(context);
        const key = agentType === 'antigravity-app' ? projectKey : root || projectKey;
        const notice = creating || key && this.automaticSpace.isCreating(key) ? creatingSpace : undefined;
        return { ok: true, status: spaces.length ? 'FOUND' : 'EMPTY', data: { agentType, root, spaces, ...(notice ? { notice } : {}) }, error: null };
    }
    private localProjectSpaces(context: CreationContext) {
        const project = this.dialogProject(context);
        const projectKey = project.hostProjectId ? sidebarKey(context.agentType, project.hostProjectId) : undefined;
        let root = projectKey ? project.root : resolve(project.root);
        if (!projectKey && !this.store.row('SELECT id FROM projects WHERE root=?', root)) {
            try { root = realpathSync(root); } catch { /* Keep the host's absolute path when the directory is unavailable. */ }
        }
        const registered = projectKey ? context.agentType === 'antigravity-app' ? {id:projectKey,root}
            : this.store.registeredCodexProject({id:project.hostProjectId!,root,name:project.name})
            : this.store.projectForDirectory(root);
        const members = sidebarAgent(context.agentType) && !projectKey ? [] : this.store.memory.directory(registered ?? {root});
        const bindings = this.store.rows(`SELECT objectId AS scopeId,spaceId,name,status FROM bindings
            WHERE objectId IN (SELECT value FROM json_each(?)) AND (? IS NULL OR connectionId=?) ORDER BY rowid`,
            JSON.stringify(members.map(peer => peer.id)),connectionError(this.config.value) ? null : this.store.connectionId(),this.store.connectionId());
        const unique = new Map<string, { spaceId: string; name: string }>();
        for (const binding of bindings) {
            if (binding.spaceId === null) continue;
            const spaceId = String(binding.spaceId), name = String(binding.name);
            if (!unique.has(spaceId) || !unique.get(spaceId)!.name && name) unique.set(spaceId, { spaceId, name });
        }
        return { agentType: context.agentType, root, projectKey, bindings, spaces: [...unique.values()],
            creating:bindings.some(binding => binding.status === 'creating') };
    }
    async unbindDialog(input: { context?: unknown; spaceId?: unknown }): Promise<UnbindResult> {
        const fail = (status: UnbindResult['status'], message: string): UnbindResult => ({ ok: false, status, data: null, error: { message } });
        if (typeof input.spaceId !== 'string' || !input.spaceId.trim()
            || Object.keys(input).some(key => !['context', 'spaceId'].includes(key)))
            return fail('INVALID_INPUT', 'Provide a Space ID; the current session determines the project and Agent');
        try {
            const context = await this.projectContext(input.context);
            if (!context) return fail('CONTEXT_MISSING', 'Valid current-session unbinding identity is missing');
            const { agentType, root, bindings, spaces } = this.localProjectSpaces(context);
            const spaceId = input.spaceId.trim();
            const target = spaces.find(space => space.spaceId === spaceId);
            if (!target)
                return { ok: true, status: 'NOT_BOUND', data: { agentType, root, spaceId, name: '', spaces }, error: null };
            this.unbind(String(bindings.find(item => item.spaceId === spaceId)!.scopeId),spaceId);
            return { ok: true, status: 'UNBOUND', data: { agentType, root, spaceId, name: target.name,
                spaces: this.localProjectSpaces(context).spaces }, error: null };
        } catch (error) {
            return fail('UNAVAILABLE', this.error(error));
        }
    }
    projectSpaces(objectId: string) {
        const scope = this.store.memory.get(objectId);
        if (!scope) throw new Error('Binding target not found');
        if (!this.store.matchesConnection(scope.connectionId)) return [];
        return this.store.spaces(objectId);
    }
    /** Only the interactive entry point may run lifecycle operations or retrieval. */
    async event(input: AgentEvent): Promise<EventResult> {
        const {userInput,deadlineAt,...event} = input;
        const empty = {sessionId:'',conversationId:null,context:'',overview:''};
        if (this.closed || event.agentType==='doubao-work' || !await this.activation(event)) return empty;
        if (!event.parentNativeSessionId && event.agentType !== 'codex-cli' && (event.event === 'session-start' || event.event === 'turn-start'))
            this.store.observeDirectory(event.agentType,event.cwd,event.nativeSessionId);
        // Grok registers lifecycle identity via createContext. Only explicit tool calls read memory.
        if (event.agentType === 'grok-build') {
            if (event.event === 'session-start') return empty;
            const capture = await this.persistCapture(event, true, deadlineAt);
            return capture ? { ...empty, ...capture, captured: true } : empty;
        }
        if (event.event==='session-start') return this.sessionStarted(event,deadlineAt);
        if (event.event==='session-end') {
            const known = this.store.row('SELECT id FROM sessions WHERE agentType=? AND nativeSessionId=?',event.agentType,event.nativeSessionId);
            if (known) this.turnRetrievals.delete(String(known.id));
        }
        // A model callback before the first prompt only reprojects the cached overview.
        if (event.event==='trace-available' && !event.records?.length && !event.turnKey && !event.nativeTurnId
            && !this.store.row('SELECT 1 FROM sessions WHERE agentType=? AND nativeSessionId=?',event.agentType,event.nativeSessionId)) {
            const scope = this.store.memory.resolve(event.agentType,event.cwd,true,event.nativeSessionId);
            return scope ? {...empty,overview:this.cachedOverview(scope.id) ?? ''} : {...empty,recallAllowed:false};
        }
        const context = await this.persistCapture(event,true,deadlineAt);
        if (event.agentType === 'qwenwork-cn' && event.event === 'turn-end' && event.nativeTurnId) {
            this.store.creation.observe({...event,createdAt:isoTime(object(event.raw).createdAt)});
            if (context && !this.store.row('SELECT 1 FROM turns WHERE sessionId=? LIMIT 1 OFFSET 1', context.sessionId)) {
                void yieldToIO().then(() => {
                    if (!this.closed) return this.projectNames.catalog(event.agentType, true);
                }).catch(error => this.diagnostic(error));
            }
        }
        if (!context) return empty;
        const session = context.sessionId && this.store.session(context.sessionId);
        const result: EventResult = {...empty,...context,captured:true};
        if (!session || !this.store.memory.forSession(session)) {
            if (session) this.turnRetrievals.delete(session.id);
            return {...result,recallAllowed:false};
        }
        if (event.agentType==='prime-agent') {
            const overview=this.overview(session);
            return {...result,overview,overviewDelivered:!!session.overviewDelivered || this.store.hostContextDelivered(session.agentType,session.nativeSessionId),context:overview};
        }
        if (this.background === 'draining' || this.io.paused) return { ...result, recallAllowed: false };
        const retrieved = await this.retrievedContext(event,result,userInput,deadlineAt);
        return {...retrieved,overview:this.overview(this.store.session(session.id)!)};
    }

    async recoverTrace(event: AgentEvent): Promise<boolean> {
        if (this.closed || event.event==='session-start' || !await this.activation(event)) return false;
        return !!await this.persistCapture(event,false);
    }

    private async persistCapture(event: AgentEvent, live: boolean, deadlineAt?: number) {
        if (!event.nativeSessionId) {
            this.store.uploads.report('session_identity_missing',{agentType:event.agentType,cwd:event.cwd});
            throw new Error('Reliable session identity or working directory is missing');
        }
        const prime = event.agentType==='prime-agent' && object(event.raw).primeNative===true;
        if (!prime) this.store.requireCaptureSpace();
        if (event.agentType==='copilot-cli' && ['agentStop','sessionEnd'].includes(String(object(event.raw).hook_event_name))) {
            if (!this.copilot.enqueue(event)) return;
            const known = this.store.row('SELECT id,currentTurnId FROM sessions WHERE agentType=? AND nativeSessionId=?',event.agentType,event.nativeSessionId);
            return {sessionId:String(known?.id ?? ''),conversationId:known?.currentTurnId ? String(known.currentTurnId) : null};
        }
        if (prime || event.agentType==='cursor-cli' || event.agentType==='codex-cli' || event.agentType==='claude-code' && object(event.raw).hook_event_name) {
            if (!live && event.agentType==='codex-cli') return this.codex.enqueue(event) ? {sessionId:'',conversationId:null} : undefined;
            const context = event.agentType==='codex-cli' ? await this.codex.context(event,deadlineAt)
                : prime ? await this.prime.context(event) : event.agentType==='cursor-cli' ? await this.cursor.context(event,live) : await this.claude.context(event,live);
            if (context) this.store.setSessionTitle(context.sessionId,event.title,event.titleRevision);
            return context;
        }
        if (event.agentType==='qwenwork-cn') {
            const original = event.records;
            event.records=qwenworkRecords(this.store,event,!live);
            if (!event.records.length && original?.length && event.event!=='turn-start') return;
        }
        const context = captureTurn(this.store,event,live);
        if (context && event.agentType==='kimi-code' && event.event==='turn-start' && event.nativeTurnId)
            this.history.queueKimi(context.sessionId,event.nativeSessionId,event.nativeTurnId);
        if (context && event.agentType==='workbuddy' && ['turn-start','turn-end','session-end'].includes(event.event)) {
            const raw = object(event.raw), path = raw.transcript_path ?? raw.transcriptPath;
            if (typeof path==='string' && isAbsolute(path)) this.history.queueWorkBuddy(context.sessionId,path);
        }
        return context;
    }
    private retrievalScope(sessionId: string, conversationId: string): string | undefined {
        if (this.closed || !this.store.validContext(sessionId, conversationId)) return;
        const session = this.store.session(sessionId)!;
        if (session.currentTurnId !== conversationId) return;
        const scope = this.store.memory.forSession(session);
        if (!scope || scope.spaceIds.some(id => this.spaceAccess.blocked(id))) return;
        const bindings = this.store.rows('SELECT connectionId,spaceId,boundAt FROM bindings WHERE objectId=? ORDER BY rowid', session.objectId);
        return JSON.stringify([this.retrievalConnectionRevision, connectionIdentity(this.config.value), scope.id, scope.enabledAt, bindings]);
    }
    private async retrievedContext(event: AgentEvent, result: EventResult, userInput?: string, deadlineAt?: number): Promise<EventResult> {
        const { sessionId, conversationId } = result;
        const scope = conversationId ? this.retrievalScope(sessionId, conversationId) : undefined;
        const base: EventResult = { ...result, context: '', retrieval: { status: scope ? 'EMPTY' : 'UNAVAILABLE', content: '' } };
        if (deadlineAt !== undefined && Date.now() >= deadlineAt)
            return { ...base, retrieval: { status: 'UNAVAILABLE', content: '' } };
        if (!conversationId) return base;
        if (!scope) {
            this.turnRetrievals.delete(sessionId);
            return { ...base, context: '' };
        }
        const nativeTurn = event.nativeTurnId ?? event.turnKey;
        const requested = event.event === 'turn-start' && nativeTurn
            ? this.store.row('SELECT id FROM turns WHERE sessionId=? AND nativeKey=turn_key(?)', sessionId, nativeTurn) : undefined;
        if (requested && requested.id !== conversationId) return { ...base, context: '', retrieval: { status: 'CONTEXT_MISSING', content: '' } };
        let entry = this.turnRetrievals.get(sessionId);
        if (entry && (entry.conversationId !== conversationId || entry.scope !== scope)) {
            this.turnRetrievals.delete(sessionId);
            entry = undefined;
        }
        if (event.event === 'session-end') { this.turnRetrievals.delete(sessionId); return base; }
        if (event.event === 'turn-start') {
            if (typeof userInput !== 'string' || !userInput.trim()) {
                this.turnRetrievals.delete(sessionId);
                return base;
            }
            if (!entry || entry.query !== userInput) {
                entry = { conversationId, query: userInput, scope };
                this.turnRetrievals.set(sessionId, entry);
                const current = entry;
                const work = (async () => {
                    try {
                        const search = await this.search({ sessionId, conversationId, query: current.query, deadlineAt });
                        if ((deadlineAt !== undefined && Date.now() >= deadlineAt) || this.turnRetrievals.get(sessionId) !== current
                            || this.retrievalScope(sessionId, conversationId) !== scope) {
                            current.result = { status: 'UNAVAILABLE', content: '' };
                            return;
                        }
                        const delivery = await deliverRecall(this.recallDirectory, search.ok ? search.data?.content ?? '' : '');
                        current.recallFile = delivery.file;
                        current.result = {
                            status: isCloudStatus(search.status) || search.status === 'NOT_BOUND' ? 'UNAVAILABLE' : search.status,
                            content: delivery.content,
                            ...(search.error ? { error: search.error } : {}),
                        };
                    } catch {
                        current.result = { status: 'UNAVAILABLE', content: '' };
                    }
                })();
                entry.pending = work;
                this.retrievalWork.add(work);
                void work.finally(() => this.retrievalWork.delete(work));
            }
        }
        if (!entry) return { ...base, retrievalMissing: true };
        if (entry.pending) {
            await entry.pending;
            entry.pending = undefined;
            // Evict only completed turns, never the one we are about to deliver.
            if (this.turnRetrievals.size > 200 && this.turnRetrievals.get(sessionId) === entry) {
                let oldest: string | undefined, completed = 0;
                for (const [id, value] of this.turnRetrievals) {
                    if (value.pending) continue;
                    if (value !== entry) oldest ??= id;
                    if (++completed > 200 && oldest !== undefined) {
                        this.turnRetrievals.delete(oldest);
                        break;
                    }
                }
            }
        }
        if (deadlineAt !== undefined && Date.now() >= deadlineAt)
            return { ...base, retrieval: { status: 'UNAVAILABLE', content: '' } };
        if (this.turnRetrievals.get(sessionId) !== entry || this.retrievalScope(sessionId, conversationId) !== entry.scope) {
            if (this.turnRetrievals.get(sessionId) === entry) this.turnRetrievals.delete(sessionId);
            return { ...base, context: '', retrieval: { status: 'CONTEXT_MISSING', content: '' } };
        }
        const context = recallText(entry.result?.content ?? '', entry.recallFile);
        return { ...base, retrieval: entry.result && { ...entry.result, content: context }, context };
    }
    overview(session: Session): string {
        return this.store.memory.forSession(session) ? this.cachedOverview(session.objectId) ?? '' : '';
    }
    private cachedOverview(scopeId: string): string | null {
        if (this.closed) return null;
        if (this.spaceAccess.inFlight || this.store.binding(scopeId)?.spaceIds.some(id =>
            this.spaceAccess.blocked(id) || (this.background !== 'idle' && !this.spaceAccess.allowed(id)))) return null;
        const content = this.store.projectOverviewContent(scopeId);
        return content === null ? null : overviewText(content);
    }
    private async refreshOverview(scopeId: string, spaceId: string, budget: RequestBudget = {}): Promise<void> {
        if (this.spaceAccess.inFlight && !await this.spaceAccess.settle()) return;
        if (this.closed || this.spaceAccess.blocked(spaceId)) return;
        const scope = this.store.memory.get(scopeId);
        if (!scope || !this.store.matchesConnection(scope.connectionId)) return;
        const binding = this.store.row('SELECT boundAt FROM bindings WHERE objectId=? AND connectionId=? AND spaceId=?', scopeId, scope.connectionId, spaceId);
        if (!binding) return;
        this.store.ensureProjectOverview(scopeId, spaceId);
        const key = JSON.stringify([scopeId, scope.connectionId, spaceId, binding.boundAt]);
        const running = this.overviewLoads.get(key);
        if (running) {
            try { await withDeadline(budget.deadlineAt, () => running); }
            catch (error) { if (!this.closed) this.store.diagnostic(this.error(error)); }
            return;
        }
        // Keep at most one fully bound project's worth of refresh work in memory.
        // Extra scopes retain their cache and retry on the next session opening.
        if (this.overviewLoads.size >= 20) {
            this.store.diagnostic('概览刷新繁忙；使用本地缓存');
            return;
        }
        const revision = this.config.revision, permission = this.spaceAccess.revision;
        const work = withDeadline(budget.deadlineAt, async () => {
            if (this.spaceAccess.inFlight) await this.spaceAccess.settle();
            if (this.closed || this.config.revision !== revision || this.spaceAccess.invalidated(permission, [spaceId])) return;
            throwIfExpired(budget.deadlineAt);
            budget.signal?.throwIfAborted();
            const data = await this.cloud.call<{ topic_detail_list: Record<string, unknown>[] }>('get/memory', { space_id: spaceId, page: 1, size: 10 }, this.cloudContext(undefined, { scopeId, spaceId }), budget);
            throwIfExpired(budget.deadlineAt);
            budget.signal?.throwIfAborted();
            if (this.spaceAccess.inFlight) await this.spaceAccess.settle();
            if (this.closed || this.config.revision !== revision || this.spaceAccess.invalidated(permission, [spaceId])) return;
            throwIfExpired(budget.deadlineAt);
            if (!Array.isArray(data.topic_detail_list)) throw new Error('云端概览缺少主题列表');
            this.store.saveProjectOverview(scopeId, scope.connectionId, spaceId, String(binding.boundAt), topicContent(data.topic_detail_list));
        }).catch(error => {
            if (!this.closed) this.store.diagnostic(this.error(error));
        });
        this.overviewLoads.set(key, work);
        try { await work; }
        finally { if (this.overviewLoads.get(key) === work) this.overviewLoads.delete(key); }
    }
    private async sessionStarted(event: AgentEvent, deadlineAt?: number): Promise<EventResult> {
        const empty: EventResult = { sessionId: '', conversationId: null, context: '', overview: '' };
        const budget = { deadlineAt: Math.min(deadlineAt ?? Infinity, Date.now() + 2000) };
        try {
            if (!await withDeadline(budget.deadlineAt, () => this.spaceAccess.check()) || this.closed) return empty;
        } catch { return empty; }
        const known = this.store.row('SELECT id,cwd,objectId FROM sessions WHERE agentType=? AND nativeSessionId=?', event.agentType, event.nativeSessionId);
        const parent = event.parentNativeSessionId && this.store.row('SELECT objectId FROM sessions WHERE agentType=? AND nativeSessionId=?', event.agentType, event.parentNativeSessionId);
        const resume = known && !parent && event.agentType !== 'codex-cli' && event.cwd !== known.cwd;
        const cwd = known && !resume ? String(known.cwd) : event.agentType === 'codex-cli' ? await this.codex.sessionDirectory(event.nativeSessionId) : event.cwd;
        const scope = known && !resume ? this.store.memory.forSession(this.store.session(String(known.id))!)
            : parent ? this.store.memory.get(String(parent.objectId)) : cwd ? this.store.memory.resolve(event.agentType, cwd, true, event.nativeSessionId) : undefined;
        if (!scope?.spaceIds.length || !this.store.matchesConnection(scope.connectionId)) return empty;
        const profile = profiles.find(item => item.agentId === event.agentType);
        if (profile && cwd) this.store.creation.observe({ agentType: event.agentType, nativeSessionId: event.nativeSessionId, cwd, event: 'session-start', parentNativeSessionId: event.parentNativeSessionId });
        this.store.db.prepare('UPDATE create_hosts SET overviewDelivered=0 WHERE agentType=? AND nativeSessionId=?').run(event.agentType, event.nativeSessionId);
        this.store.db.prepare('UPDATE sessions SET overviewDelivered=0 WHERE agentType=? AND nativeSessionId=?').run(event.agentType, event.nativeSessionId);
        await Promise.all(scope.spaceIds.map(spaceId => this.refreshOverview(scope.id, spaceId, budget)));
        if (this.closed || !this.store.matchesConnection(scope.connectionId) || this.store.memory.get(scope.id)?.enabledAt !== scope.enabledAt
            || sidebarAgent(event.agentType) && this.store.memory.resolve(event.agentType, event.cwd, true, event.nativeSessionId)?.id !== scope.id) return empty;
        const session = known && known.objectId === scope.id ? this.store.session(String(known.id)) : undefined;
        let result = { ...empty, sessionId: session?.id ?? '', conversationId: session?.currentTurnId ?? null };
        // A resume may retain the current turn's recall, but never starts another search.
        if (session && event.agentType !== 'prime-agent') {
            try { result = await withDeadline(budget.deadlineAt, () => this.retrievedContext(event, result, undefined, budget.deadlineAt)); }
            catch { /* Overview fallback must not wait for an in-flight turn search. */ }
        }
        if (this.closed || this.store.memory.get(scope.id)?.enabledAt !== scope.enabledAt || !this.store.matchesConnection(scope.connectionId)) return empty;
        const overview = this.cachedOverview(scope.id) ?? '';
        return { ...result, overview, context: [overview, result.context].filter(Boolean).join('\n\n'), overviewDelivered: false };
    }
    async bind(objectId: string, spaceId: string) {
        const scope = this.store.memory.get(objectId);
        if (!scope) throw new Error('Select an Agent and project binding');
        spaceId = spaceId.trim();
        const revision = this.config.revision;
        await this.spaceAccess.require(spaceId);
        if (this.config.revision !== revision) throw new Error('The cloud connection changed; rebind the project');
        const result = this.automatic.bind(objectId, spaceId, () => this.store.bind(objectId, spaceId, this.config.value.baseUrl));
        this.wake();
        if (this.store.memory.directory({id:scope.projectId}).some(peer => peer.agentType === 'doubao-work')) await this.doubao.configure();
        return { ...result, overview: this.cachedOverview(objectId) };
    }
    unbind(scopeId: string, spaceId: string) {
        const binding = this.store.binding(scopeId);
        if (binding && !connectionError(this.config.value) && !this.store.matchesConnection(binding.connectionId))
            throw new Error('Switch back to the original cloud connection to manage this binding');
        const result = this.store.unbind(scopeId, spaceId);
        this.automatic.bindingChanged();
        this.wake();
        const scope = this.store.memory.get(scopeId);
        if (scope && this.store.memory.directory({id:scope.projectId}).some(peer => peer.agentType === 'doubao-work'))
            void this.doubao.configure().catch(error => this.diagnostic(error));
        return result;
    }
    add(input: Record<string, unknown>) { return addMemory(this, input); }
    searchCloudBudget(search: SearchIdentity, beforeSend: () => Promise<void>): CloudBudget {
        search.pause();
        return {
            signal: search.disconnected,
            beforeSend: () => search.recheck(beforeSend),
            // Only fresh hostname connections use the main process's libuv pool.
            lookup: (host, options, done) => {
                const stalled = () => {
                    this.pendingSearchLookups.delete(stalled);
                    done(new FileBusy(true), '');
                };
                if (this.io.probeStalled) return stalled();
                this.pendingSearchLookups.add(stalled);
                lookup(host, options, (error, address, family) => {
                    if (this.pendingSearchLookups.delete(stalled)) done(error, address, family);
                });
            }
        };
    }
    private searchTurn(input: { context?: string; sessionId?: string; conversationId?: string }, identity?: CreationContext) {
        if (input.context !== undefined) {
            if (input.sessionId !== undefined || input.conversationId !== undefined) return;
            return identity && (identity.agentType === 'codex-cli'
                ? this.store.contextForCodex(identity.nativeSessionId, identity.nativeTurnId)
                : this.store.creation.memoryTurn(identity));
        } else if (input.sessionId && input.conversationId && this.store.session(input.sessionId)?.agentType !== 'doubao-work') {
            return { sessionId: input.sessionId, conversationId: input.conversationId };
        }
    }
    async search(input: {
        context?: string;
        sessionId?: string;
        conversationId?: string;
        query?: string;
        options?: Record<string, unknown>;
        deadlineAt?: number;
    }, search?: SearchIdentity): Promise<SearchResult> {
        const fail = (status: SearchStatus, message: string): SearchResult => ({ ok: false, status, data: null, error: { message } });
        const { query } = input;
        if (typeof query !== 'string' || !query.trim())
            return fail('INVALID_QUERY', 'Query must not be empty');
        if (this.spaceAccess.inFlight && !await (search ? search.wait(() => this.spaceAccess.settle()) : this.spaceAccess.settle()))
            return fail('UNAVAILABLE', 'Cloud connection changed during the request');
        let identity: CreationContext | undefined;
        if (input.context !== undefined && input.sessionId === undefined && input.conversationId === undefined) {
            identity = await this.projectContext(input.context, search);
            if (!identity) return fail('CONTEXT_MISSING', 'The current host identity has expired');
            if (!contextScope(this, identity)?.spaceIds.length) {
                const result = await personalMemory(this, { command: 'search', input: { ...input.options, query }, context: input.context },
                    search && { identity, budget: search });
                if (!result.ok) return { ok:false, data:null, error:result.error,
                    status:result.status === 'CONTEXT_MISSING' || isCloudStatus(result.status) ? result.status : 'UNAVAILABLE' };
                const content = String(object(result.data).content ?? '');
                return { ok: true, status: content ? 'FOUND' : 'EMPTY', data: { content }, error: null };
            }
        }
        if (input.options && Object.keys(input.options).length)
            return fail('INVALID_QUERY', 'Extended project-search arguments are not yet supported');
        const turn = this.searchTurn(input, identity);
        if (!turn || !this.store.validContext(turn.sessionId, turn.conversationId))
            return fail('CONTEXT_MISSING', 'Invalid current session or turn identity');
        const session = this.store.session(turn.sessionId)!;
        const scope = this.store.memory.forSession(session);
        if (!scope) return fail('UNAVAILABLE', 'Memory is not enabled for the current Agent and project');
        const assertSnapshot = bindingSnapshot(this, scope);
        const assertBindings = () => {
            assertSnapshot();
            if (sidebarAgent(session.agentType) && this.store.memory.forSession(session)?.id !== scope.id)
                throw new ReadFailure(failure('NOT_BOUND', 'Project scope changed'));
        };
        try {
            throwIfExpired(input.deadlineAt);
            if (this.spaceAccess.inFlight) await (search ? search.wait(() => this.spaceAccess.settle()) : this.spaceAccess.settle());
            assertBindings();
            const beforeSend = async () => {
                if (this.spaceAccess.inFlight) await this.spaceAccess.settle();
                // Admission or retry may have crossed a turn boundary.
                const current = this.searchTurn(input, input.context === undefined ? undefined : await this.projectContext(input.context, search));
                if (current?.sessionId !== turn.sessionId || current.conversationId !== turn.conversationId
                    || !this.store.validContext(turn.sessionId, turn.conversationId))
                    throw new ReadFailure(failure('CONTEXT_MISSING', 'The current host identity has expired'));
                assertBindings();
            };
            const { content } = await this.cloud.call<{ content: string }>('search/memory', { user_id: this.config.value.uploadUserId, query, space_ids: scope.spaceIds, include_memory_view: ['detail_factual', 'preference', 'tool_memory', 'skill', 'profile', 'event', 'project'] }, this.cloudContext(session, { conversationId: turn.conversationId }), search ? this.searchCloudBudget(search, beforeSend) : { deadlineAt: input.deadlineAt, beforeSend });
            if (this.spaceAccess.inFlight) await this.spaceAccess.settle();
            throwIfExpired(input.deadlineAt);
            assertBindings();
            this.store.recall(session.id, turn.conversationId, 'search', query, content, 'returned');
            return { ok: true, status: content ? 'FOUND' : 'EMPTY', data: { content }, error: null };
        }
        catch (error) {
            if (error instanceof FileBusy) throw error;
            this.store.diagnostic(this.error(error));
            this.store.recall(session.id, turn.conversationId, 'search', query, '', 'failed');
            const result = operationFailure(error, this.error(error));
            return { ...result, status:result.status === 'NOT_BOUND' || result.status === 'CONTEXT_MISSING' || isCloudStatus(result.status) ? result.status : 'UNAVAILABLE' };
        }
    }
    sync(): Promise<void> {
        if (this.closed) return Promise.resolve();
        if (this.syncing) return this.syncing;
        this.syncing = this.runSync().finally(() => {
            this.syncing = null;
            if (this.historyReady()) this.wake(); else this.schedule();
        });
        return this.syncing;
    }
    private nextRecallCleanup = 0;
    private nextTrimCheck = 0;
    private pruneTraces() {
        return this.pruning ??= this.pruneTraceBatches().finally(() => { this.pruning = undefined; });
    }
    private async pruneTraceBatches() {
        if (this.expireStalledUploads && this.deliveries.expireStalled(this.sendingTo?.batchId))
            this.automatic.bindingChanged();
        this.automatic.expireSessions();
        const pressure = this.store.captureCapacity().usedBytes >= trimThreshold;
        const maxId = pressure ? Number(this.store.row('SELECT max(id) AS id FROM traces')?.id ?? 0) : 0;
        while (!this.closed && this.store.expireLiveTraces(this.deliveries)) await yieldToIO();
        if (this.closed) return;
        this.store.pruneMetadata();
        if (this.io.canScan && Date.now() >= this.nextRecallCleanup) {
            this.nextRecallCleanup = Date.now() + 60 * 60 * 1000;
            await this.io.run('cleanup', () => pruneRecallFiles(this.recallDirectory));
        }
        if (!pressure || this.closed) return;
        this.nextTrimCheck = Date.now() + 60000;
        let average = 0;
        while (!this.closed && maxId) {
            const before = this.store.captureCapacity().usedBytes;
            if (before <= trimTarget) break;
            const limit = average > 0 ? Math.min(100,Math.max(1,Math.floor((before-trimTarget)/average))) : 100;
            const removed = this.store.expireLiveTraces(this.deliveries,{maxId,limit,bytes:before-trimTarget});
            if (!removed) break;
            await yieldToIO();
            if (!this.closed) average = (before-this.store.captureCapacity().usedBytes)/removed;
        }
    }
    private async runSync() {
        await this.pruneTraces();
        await this.capture();
        // Internal synchronization is bounded so capture and upload cannot drain forever.
        for (let pass = 0; pass < 20 && this.background !== 'draining'; pass++) {
            await this.upload();
            if (this.closed) return;
            if (!this.preparing && !this.historyReady()) break;
            await this.prepareHistory();
        }
    }
    private historyReady() {
        return !this.pendingResult && this.background !== 'draining' && this.io.canScan && !this.preparing && !this.spaceAccess.inFlight && !this.config.value.paused && !connectionError(this.config.value)
            && !!this.automatic.next(this.sendingTo);
    }
    private prepareHistory(): Promise<void> {
        if (this.preparing) return this.preparing;
        const job = this.automatic.next(this.sendingTo);
        if (!job) return Promise.resolve();
        this.preparing = this.io.run('history', () => this.automatic.advance(job)).finally(() => { this.preparing = null; });
        return this.preparing;
    }
    private upload(): Promise<void> {
        if (this.uploading) return this.uploading;
        this.uploading = this.uploadDue().finally(() => { this.uploading = null; });
        return this.uploading;
    }
    private async uploadDue() {
        if (this.closed) return;
        if (this.pendingResult && !await this.flushUploadResult()) return;
        this.refreshAgentConfiguration();
        this.deliveries.settleAccepted();
        this.deliveries.expire();
        if (this.config.value.paused || connectionError(this.config.value)) return;
        this.liveQueued = true;
        // Claim only the next batch. After each receipt recheck access and prefer
        // newly queued live turns to unsent history, including during a rebind.
        for (let sent = 0; sent < 20; sent++) {
            if (this.spaceAccess.inFlight && !await this.spaceAccess.settle()) break;
            if (this.background === 'draining' || this.config.value.paused || connectionError(this.config.value)) break;
            if (this.liveQueued) {
                this.liveQueued = false;
                this.deliveries.queueLive();
            }
            if (this.uploadThrottle && Date.now() < this.uploadThrottle.until) break;
            const queued = this.deliveries.nextPending();
            if (!queued) break;
            const delivery = this.deliveries.ready(queued);
            if (!delivery) continue;
            const scope = this.store.memory.get(String(delivery.objectId));
            if (!scope?.spaceIds.includes(String(delivery.spaceId)) || scope.connectionId !== delivery.connectionId || scope.connectionId !== connectionIdentity(this.config.value)) continue;
            this.sendingTo = { scopeId: scope.id, spaceId: String(delivery.spaceId), batchId: String(delivery.batchId) };
            try { await this.sendDelivery(delivery); }
            finally { this.sendingTo = undefined; }
            if (this.pendingResult) return;
            await yieldToIO();
        }
    }
    private async sendDelivery(delivery: Record<string, any>) {
        const attempts = Number(delivery.attempts) + 1;
        const userId = delivery.userId ?? this.config.value.uploadUserId;
        this.deliveries.update(delivery, { status: 'sending', attempts, userId });
        let taskId: string;
        try {
            const data = await this.cloud.call<{ success: boolean; task_id?: string; status?: string }>('add/message',
                this.deliveries.request(String(delivery.sessionId), String(delivery.spaceId), JSON.parse(String(delivery.messages)), userId),
                this.deliveryContext(delivery), { beforeSend: async () => {
                    if (!this.deliveries.authorized(delivery))
                        throw Object.assign(new Error('会话所属项目与上传目标不一致，保留原快照'), { projectChanged: true, uncertain: false });
                } });
            if (data.success !== true || typeof data.task_id !== 'string' || !data.task_id.trim()) throw Object.assign(new Error('上传缺少接收确认或task_id'), { uncertain: true });
            taskId = data.task_id;
        } catch (error) {
            const failure = error as { projectChanged?: boolean; uncertain?: boolean; retryAfterMs?: number; httpStatus?: number; businessCode?: string | number };
            if (!failure.projectChanged) this.store.uploads.report(failure.uncertain ? 'acceptance_unknown'
                : failure.httpStatus === 429 || String(failure.businessCode) === '40309' ? 'rate_limited'
                : failure.httpStatus || failure.businessCode ? 'cloud_rejected' : 'transport_failed',
                { sessionId:delivery.sessionId,batchId:delivery.batchId,scopeId:delivery.objectId,spaceIds:[delivery.spaceId],
                    connectionId:delivery.connectionId,attempts,httpStatus:failure.httpStatus,businessCode:failure.businessCode,
                    status:failure.uncertain || uploadLimitError(failure.businessCode) ? 'blocked' : 'pending' });
            if (failure.projectChanged) {
                if (this.store.suspendedSpaces.has(String(delivery.spaceId)) && this.deliveries.isPending(delivery)) {
                    this.deliveries.update(delivery,{status:'pending',attempts:attempts-1});
                    return;
                }
                this.deliveries.update(delivery, { status: 'cancelled', error: this.error(error) });
                return;
            }
            // A rate-limited response can follow acceptance. Hold this batch for
            // review and back off the next unsent batch, never replay this one.
            if (String(failure.businessCode) === '40309' && delivery.connectionId === this.store.connectionId()) {
                const failures = (this.uploadThrottle?.failures ?? 0) + 1;
                this.uploadThrottle = { failures, until: Date.now() + retryDelay(failures, failure.retryAfterMs) };
            }
            const limitError = uploadLimitError(failure.businessCode);
            if (!this.deliveries.isPending(delivery)) {
                if (!limitError && failure.uncertain === false) this.deliveries.recordLateRejection(delivery);
                return;
            }
            if (limitError) {
                return this.saveUploadResult(delivery, attempts, { status: 'blocked', nextRunAt: 0, error: limitError });
            }
            const delay = retryDelay(attempts, failure.retryAfterMs);
            return this.saveUploadResult(delivery, attempts, { status: failure.uncertain ? 'blocked' : 'pending', nextRunAt: Date.now() + delay, error: this.error(error) }, failure.uncertain === false);
        }
        this.uploadThrottle = undefined;
        await this.saveUploadResult(delivery, attempts, { status: 'accepted', taskId, processingStatus: null, nextRunAt: 0, error: null });
    }

    private async saveUploadResult(delivery: Record<string, any>, attempts: number, values: Record<string, unknown>, rejected = false) {
        const { batchId, connectionId, spaceId } = delivery;
        this.pendingResult = { batchId, connectionId, spaceId, attempts, values, rejected };
        await this.flushUploadResult();
    }
    private async flushUploadResult() {
        const result = this.pendingResult;
        if (!result) return true;
        const { batchId, connectionId, spaceId, attempts, values } = result;
        for (const wait of [0, 25, 100]) {
            if (wait) await delay(wait);
            try {
                // A rebind can cancel an in-flight attempt. Only a late acceptance
                // may override cancellation, and only for the original destination.
                const row = this.store.row('SELECT status,attempts,acceptanceUnknown FROM batch_deliveries WHERE batchId=? AND connectionId=? AND spaceId=?',
                    batchId, connectionId, spaceId);
                if (row?.attempts === attempts && row.acceptanceUnknown) {
                    if (row.status === 'sending' || values.status === 'accepted') this.deliveries.update(result, values);
                    else if (result.rejected) this.deliveries.recordLateRejection(result);
                }
                this.pendingResult = undefined;
                return true;
            } catch (error) {
                if (isSqliteBusy(error)) continue;
                this.pendingResult = undefined;
                this.diagnostic(new Error('UPLOAD_RESULT_WRITE_FAILED code=' + (object(error).errcode ?? 'unknown')));
                if (this.deliveries.isPending(result))
                    this.deliveries.update(result, { status: 'blocked', error: '上传结果保存失败，待核对' });
                return true;
            }
        }
        this.uploadRetryAt = Date.now() + 1000;
        this.diagnostic(new Error('UPLOAD_RESULT_WRITE_BUSY'));
        return false;
    }

    error(error: unknown) {
        if (error instanceof SyntaxError) return 'Invalid JSON data';
        const message = error instanceof Error ? error.message : String(error);
        return this.config.value.apiKey ? message.replaceAll(this.config.value.apiKey, '[REDACTED]') : message;
    }
}
