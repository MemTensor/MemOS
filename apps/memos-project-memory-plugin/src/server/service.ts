import { sidebarAgent, sidebarKey, sidebarProject, supportsSidebarProject } from '../adapters/_shared/sidebar-project.ts';
import { KimiCalls } from './kimi-calls.ts';
import { captureTurn } from '../storage/turn-capture.ts';
import { recoverCaptures } from '../adapters/_shared/capture-inbox.ts';
import { createHmac, timingSafeEqual } from 'node:crypto';
import { setImmediate as yieldToIO } from 'node:timers/promises';
import { setTimeout as delay } from 'node:timers/promises';
import { realpathSync } from 'node:fs';
import { directoryKey } from '../storage/directory-bindings.ts';
import { Worker } from 'node:worker_threads';
import { qwenworkRecords } from '../adapters/qwenwork-cn/capture.ts';
import { isoTime, object } from '../adapters/_shared/transcript.ts';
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
import { Store, type Session } from '../storage/store.ts';
import { CloudClient, uploadLimitError, type CloudContext } from '../cloud/client.ts';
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
import { SpaceSwitch } from './space-switch.ts';
import { AutomaticSpace } from './automatic-space.ts';
import { addMemory } from './add.ts';
export type { AddResult } from './add.ts';
import { HistoryService } from './history.ts';
import { Deliveries, retryDelay, type UploadTarget } from '../storage/deliveries.ts';
import { migrateUserId } from '../storage/user-id-migration.ts';
import { discoverProjectCatalog, discoverProjects, isWorkBuddyTemporaryDirectory, type Project } from '../adapters/projects.ts';
import { adapterInstalled, installAdapter, listInstalledAgents, uninstallAdapter } from '../adapters/installer.ts';
import { profiles } from '../adapters/registry.ts';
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
    private capturing: Promise<void> | null = null;
    private nextRecovery = 0;
    private lastStorageStatus: ReturnType<Store['captureCapacity']>['status'] = 'ok';
    private uploading: Promise<void> | null = null;
    private sendingTo?: UploadTarget;
    private uploadThrottle?: { until: number; failures: number };
    private timer?: NodeJS.Timeout;
    private pruning?: Promise<void>;
    private captureTimer?: NodeJS.Timeout;
    private nextTitleRefresh = 0;
    private fallbackTimer?: NodeJS.Timeout;
    private scheduledAt = Infinity;
    private background = false;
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
    private sessionRead?: Promise<ReturnType<Store['orderedSessions']>>;
    readonly codex: CodexCapture;
    readonly keyedMcpCalls = new ShellCalls(input => this.bindMcpContext(input), mcpCallSignature);
    readonly grokMcpCalls = new ShellCalls(input => this.bindMcpContext(input), mcpCallSignature);
    readonly kimiCalls: KimiCalls;
    readonly shellCalls = new ShellCalls(input => this.bindContext(input));
    readonly claude: ClaudeCapture;
    readonly cursor: CursorCapture;
    readonly copilot: CopilotCapture;
    readonly prime: PrimeCapture;
    readonly doubao: DoubaoRuntime;
    readonly history: HistoryService;
    readonly deliveries: Deliveries;
    readonly spaceAccess: SpaceAccess;
    readonly spaceSwitch = new SpaceSwitch(this);
    private readonly automatic: AutomaticHistory;
    private readonly automaticSpace: AutomaticSpace;
    private preparing: Promise<void> | null = null;
    private liveQueued = true;
    private projectCache = new Map<string, Project[]>();
    private projectLoads = new Map<string, Promise<Project[]>>();
    private home?: string;
    private creations = new Map<string, Promise<CreateResult>>();
    constructor(dataDir: string, options: CodexCaptureOptions & { home?: string } = {}) {
        this.home = options.home;
        this.kimiCalls = new KimiCalls(this,options.home);
        this.dataDirectory = dataDir;
        this.recallDirectory = resolve(dataDir, 'recall-files');
        this.config = new Configuration(dataDir, { home: options.home }); this.store = new Store(join(dataDir, 'memory.sqlite'), this.config, options.home); this.cloud = new CloudClient(this.config, failure => this.store.cloudDiagnostics.record(failure));
        this.personal = new PersonalCloud(this.config, failure => this.store.cloudDiagnostics.record(failure), this.cloud);
        this.claude = new ClaudeCapture(this.store);
        this.cursor = new CursorCapture(this.store, options.home);
        this.copilot = new CopilotCapture(this.store);
        this.doubao = new DoubaoRuntime(this.store, options.home, identity => this.initializeNativeSpace(identity));
        this.prime = new PrimeCapture(this.store, options.home, identity => this.initializeNativeSpace(identity));
        this.codex = new CodexCapture(this.store, options); this.history = new HistoryService(this.store, options); this.deliveries = new Deliveries(this.store);
        migrateUserId(this.store, this.config);
        this.automatic = new AutomaticHistory(this.store, this.history, this.deliveries, options);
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
    private cloudContext(session: Session | undefined, extra: CloudContext = {}): CloudContext {
        const scopeId = session?.objectId ?? extra.scopeId;
        const scope = scopeId ? this.store.memory.get(scopeId) : undefined;
        return { ...(session ? { sessionId: session.id, conversationId: session.currentTurnId, agentType: session.agentType } : {}),
            ...(scope ? { scopeId: scope.id, projectId: scope.projectId, projectName: scope.name, agentType: scope.agentType } : {}), ...extra };
    }
    private deliveryContext(delivery: Record<string, unknown>): CloudContext {
        const batch = this.store.row('SELECT conversationId FROM batches WHERE id=?', String(delivery.batchId));
        const turns = batch?.conversationId ? [batch.conversationId] : this.store.rows('SELECT DISTINCT t.conversationId FROM batch_traces bt JOIN traces t ON t.id=bt.traceId WHERE bt.batchId=? AND t.conversationId IS NOT NULL', String(delivery.batchId)).map(row => row.conversationId);
        return this.cloudContext(this.store.session(String(delivery.sessionId)), { conversationId: turns.length === 1 ? String(turns[0]) : null,
            batchId: String(delivery.batchId), spaceId: String(delivery.spaceId), ...(delivery.taskId ? { taskId: String(delivery.taskId) } : {}) });
    }
    close() { void this.stop(); }
    stop(drained?: Promise<unknown>, graceful = false): Promise<void> {
        if (this.stopping) return this.stopping;
        this.closed = true;
        const checking = this.spaceAccess.inFlight;
        this.spaceAccess.close();
        this.kimiCalls.clear();
        this.shellCalls.clear();
        this.grokMcpCalls.clear();
        this.keyedMcpCalls.clear();
        this.turnRetrievals.clear();
        clearTimeout(this.timer); clearInterval(this.captureTimer); clearInterval(this.fallbackTimer);
        const viewerReader = this.viewerReader;
        const viewerStopped = graceful ? undefined : viewerReader?.terminate();
        this.viewerReader = undefined;
        const release = () => {
            this.cloud.close(); this.personal.close();
            this.doubao.close(); this.history.close(); this.claude.close(); this.cursor.close(); this.copilot.close(); this.prime.close();
            return [this.automatic.close(), this.codex.close()].filter(Boolean);
        };
        const readers = graceful ? [] : release();
        const work = [drained, checking, viewerStopped, this.sessionRead, this.syncing, this.capturing, this.uploading, this.preparing, this.pruning, ...this.overviewLoads.values(), ...this.retrievalWork, ...this.automaticSpace.close(), ...readers].filter(Boolean);
        if (!work.length && !viewerReader && !graceful) { this.store.close(); return this.stopping = Promise.resolve(); }
        return this.stopping = Promise.allSettled(work).then(async () => {
            if (graceful) await Promise.all([viewerReader?.terminate(), ...release()]);
            this.store.close();
        });
    }
    start() {
        if (this.background || this.closed) return;
        this.refreshAgentConfiguration();
        this.background = true;
        if (!connectionError(this.config.value)) void this.spaceAccess.refresh();
        // Native transcripts can finish after their hook returns.
        this.captureTimer = setInterval(() => { void this.capture().catch(error => this.diagnostic(error)); }, 1000);
        const maintain = () => {
            void this.pruneTraces().catch(error => this.diagnostic(error));
            this.wake();
        };
        this.fallbackTimer = setInterval(maintain, 60000);
        this.captureTimer.unref(); this.fallbackTimer.unref();
        maintain();
    }
    private diagnostic(error: unknown) { if (!this.closed) this.store.diagnostic(this.error(error)); }
    private wake() {
        if (!this.background || this.closed) return;
        this.rerun = true;
        this.schedule(Date.now());
    }
    private schedule(at?: number) {
        if (!this.background || this.closed) return;
        if (at === undefined) {
            at = this.deliveries.nextRun(this.uploading ? [] : ['pending']);
            if (at !== undefined && this.uploadThrottle) at = Math.max(at, this.uploadThrottle.until);
        }
        if (at === undefined || at >= this.scheduledAt) return;
        clearTimeout(this.timer); this.scheduledAt = at;
        this.timer = setTimeout(() => {
            this.scheduledAt = Infinity;
            this.deliveries.expire();
            if (!this.uploading) {
                this.rerun = false;
                void this.upload().catch(error => this.diagnostic(error)).finally(() => {
                    if (this.closed) return;
                    if (this.rerun || this.historyReady()) this.wake(); else this.schedule();
                });
            }
            if (this.historyReady()) void this.prepareHistory().catch(error => this.diagnostic(error)).finally(() => this.wake());
            this.schedule();
        }, Math.max(0, Math.min(at - Date.now(), 2147483647)));
        this.timer.unref();
    }
    private async capture(): Promise<void> {
        if (this.closed) return;
        if (this.capturing) return this.capturing;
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
        this.capturing = (async () => {
            await recoverCaptures(this.dataDirectory,this.store.home,event=>this.recoverTrace(event),error=>this.diagnostic(error));
            for (const capture of [this.claude, this.cursor, this.copilot, this.prime]) {
                if (this.closed) return;
                await capture.flush();
            }
            if (this.closed) return;
            await this.history.flushWorkBuddy();
            if (this.background && Date.now()>=this.nextRecovery) {
                await this.history.recoverNative(this.nextRecovery!==0);
                this.nextRecovery=Date.now()+60000;
                if (this.closed) return;
            }
            const refreshTitles = Date.now() >= this.nextTitleRefresh;
            await this.captureCodex(false, refreshTitles);
            if (refreshTitles) this.nextTitleRefresh = Date.now() + 30_000;
        })().finally(() => { this.capturing = null; });
        return this.capturing;
    }
    async captureCodex(forceDiscovery = false, refreshTitles = true) {
        if (this.closed) return;
        this.refreshAgentConfiguration();
        if (refreshTitles) this.store.syncSidebarAssignments();
        await this.codex.flush(forceDiscovery);
        if (!this.closed && refreshTitles) await this.refreshSessionTitles();
    }
    async refreshSessionTitles() {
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
    configure(value: Parameters<Configuration['update']>[0]) {
        const previous = connectionIdentity(this.config.value);
        const previousUserId = this.config.value.userId;
        const result = this.config.update(value);
        const connectionChanged = connectionIdentity(this.config.value) !== previous;
        if (connectionChanged || this.config.value.userId !== previousUserId) {
            this.retrievalConnectionRevision++;
            this.turnRetrievals.clear();
        }
        if (connectionChanged) {
            this.uploadThrottle = undefined;
            this.spaceAccess.reset();
            if (this.background && !connectionError(this.config.value)) void this.spaceAccess.refresh();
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
        return result;
    }
    async activation(input: { agentType: string; cwd: string; nativeSessionId?: string; parentNativeSessionId?: string }) {
        if (!input.agentType || !isAbsolute(input.cwd)) return false;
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
    private readSessions(): Promise<ReturnType<Store['orderedSessions']>> {
        if (this.closed) return Promise.reject(new Error('Service is closed'));
        if (this.sessionRead) return this.sessionRead;
        const path = this.store.db.location();
        if (!path) return Promise.resolve(this.store.orderedSessions());
        if (!this.viewerReader) {
            const reader = new Worker(new URL('./viewer-reader.ts', import.meta.url), { workerData: { path, home: this.home } });
            this.viewerReader = reader;
            const reset = () => { if (this.viewerReader === reader) this.viewerReader = undefined; };
            // Also handle idle failures, when there is no request-specific listener.
            reader.on('error', reset);
            reader.on('exit', reset);
        }
        const reader = this.viewerReader;
        this.sessionRead = new Promise<ReturnType<Store['orderedSessions']>>((resolve, reject) => {
            const finish = (error?: Error, sessions?: ReturnType<Store['orderedSessions']>) => {
                reader.off('message', onMessage); reader.off('error', onError); reader.off('exit', onExit);
                reader.unref();
                if (error) reject(error); else resolve(sessions!);
            };
            const onMessage = (message: { sessions?: ReturnType<Store['orderedSessions']>; error?: string }) =>
                finish(message.error ? new Error(message.error) : undefined, message.sessions);
            const onError = (error: Error) => finish(error);
            const onExit = (code: number) => finish(new Error(`Viewer reader exited (${code})`));
            reader.once('message', onMessage); reader.once('error', onError); reader.once('exit', onExit);
            reader.ref();
            try { reader.postMessage(null); } catch (error) { finish(error instanceof Error ? error : new Error(String(error))); }
        }).finally(() => { this.sessionRead = undefined; });
        return this.sessionRead;
    }
    async sessionIndex() {
        if (this.closed) throw new Error('Service is closed');
        this.store.syncSidebarAssignments();
        const all = await this.readSessions();
        const projects = this.store.rows('SELECT id,name,root FROM projects').map(project => {
            const first = all.find(session => session.projectId === project.id);
            return { ...project, firstActivityAt: first?.sourceStartedAt ?? first?.createdAt ?? null };
        });
        const bindings = this.store.memory.all(true).map(scope => ({
            id: scope.id, projectId: scope.projectId, name: scope.name, agentType: scope.agentType, spaceIds: scope.spaceIds,
            active: !!scope.enabledAt && scope.spaceIds.length > 0 && scope.connectionId === connectionIdentity(this.config.value),
        }));
        const sessions = all.filter(s => this.visibleSession(String(s.id))).map(s => ({
            id: s.id, nativeSessionId: s.nativeSessionId, projectId: s.projectId, objectId: s.objectId, agentType: s.agentType,
            title: s.title, cwd: s.cwd, createdAt: s.createdAt, updatedAt: s.updatedAt, turnCount: s.turnCount,
            sourceStartedAt: s.sourceStartedAt, lastActivityAt: s.lastActivityAt, sourceKind: s.sourceKind,
        }));
        return { projects, bindings, sessions };
    }
    async viewerOverview() {
        const index = await this.sessionIndex();
        const visible = JSON.stringify(index.sessions.map(session => session.id));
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
        const creating = new Set(this.store.rows("SELECT objectId FROM bindings WHERE spaceId IS NULL AND status='creating'").map(row => row.objectId));
        return this.store.memory.all(true).filter(scope => !scope.spaceIds.length || this.store.matchesConnection(scope.connectionId)).map(scope => {
            const configured = this.store.memory.configured(scope.agentType);
            const bindingStatus = scope.spaceIds.length ? 'bound'
                : creating.has(scope.id) || this.automaticSpace.isManualCreation(directoryKey(scope.root, scope.projectId) ?? scope.root) ? 'creating' : 'unbound';
            return { ...scope, bindingStatus, configured, active: configured && !!scope.enabledAt && scope.spaceIds.length > 0
                && scope.connectionId === connectionIdentity(this.config.value) };
        });
    }
    async sessionPage(projectId: string | null, page: number, size: number) {
        if (projectId && !this.store.row('SELECT id FROM projects WHERE id=?', projectId)) return undefined;
        const sessions = (await this.readSessions()).filter(session =>
            (projectId ? session.projectId === projectId : !session.projectId) && this.visibleSession(String(session.id)));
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
        if (uninstall) this.store.db.prepare('UPDATE agent_capture_periods SET endedAt=? WHERE agentType=? AND endedAt IS NULL').run(new Date().toISOString(),id);
        else this.store.memory.captureStart(id);
        this.refreshAgentConfiguration();
        if (id === 'doubao-work') await this.doubao.configure();
        if (id === 'codex-cli' && !uninstall) return { ...result, authorization: await this.codexAuthorization() };
        return result;
    }
    codexAuthorization() { return codexAuthorization.check({ home: this.home }); }
    installedAdapters() { return listInstalledAgents({ home: this.home }); }
    async projects(agentType: string, refresh = false) {
        const agent = profiles.find(profile => profile.agentId === agentType);
        if (!agent || !await adapterInstalled(agent, { home: this.home })) return [];
        const catalog: Project[] | undefined = sidebarAgent(agentType)
            ? this.store.sidebarCatalog(agentType)!.list().map(project => ({ name: project.name, root: project.root, hostProjectId: project.id }))
            : await discoverProjectCatalog(agentType, { home: this.home });
        if (catalog && agentType === 'doubao-work') {
            this.store.memory.syncDoubaoNames(catalog.filter(project => !project.bindingUnavailable));
            this.projectCache.set(agentType, catalog);
        }
        if (!catalog && (refresh || !this.projectCache.has(agentType))) {
            let loading = this.projectLoads.get(agentType);
            if (!loading) {
                loading = discoverProjects(agentType, { home: this.home }).then(found => {
                    this.projectCache.set(agentType, found);
                    return found;
                }).finally(() => this.projectLoads.delete(agentType));
                this.projectLoads.set(agentType, loading);
            }
            await loading;
        }
        const candidates: Project[] = [...(catalog ?? this.projectCache.get(agentType) ?? [])];
        if (agentType === 'workbuddy') {
            candidates.unshift(...this.store.workbuddyProjects.list().map(project => ({
                name: project.name, root: project.root, hostProjectId: project.id,
            })));
        }
        if (!catalog || agentType === 'workbuddy') {
            const seen = new Set(candidates.map(project => project.root));
            const add = (row: { root: unknown; name: unknown }) => {
                const root = String(row.root);
                if (seen.has(root) || agentType === 'workbuddy' && isWorkBuddyTemporaryDirectory(root)) return;
                seen.add(root);
                candidates.push({ name: String(row.name), root });
            };
            for (const session of this.store.rows('SELECT s.cwd,s.nativeSessionId,s.parentNativeSessionId,t.name FROM sessions s JOIN tasks t ON t.id=s.taskId WHERE s.agentType=? ORDER BY s.createdAt DESC', agentType)) {
                if (agentType === 'workbuddy' && this.store.projectIdentity(agentType, String(session.nativeSessionId),
                    typeof session.parentNativeSessionId === 'string' ? session.parentNativeSessionId : undefined) !== undefined) continue;
                add({ name: session.name, root: session.cwd });
            }
            for (const project of this.store.rows('SELECT p.id,p.name,p.root FROM projects p JOIN project_agents a ON a.projectId=p.id WHERE a.agentType=? ORDER BY p.createdAt', agentType)) {
                if (sidebarProject(String(project.id))) continue;
                add({ name: project.name, root: project.root });
            }
        }
        const projects = new Map<string, Project & { id?: string; spaceIds?: string[]; bindingStatus?: string }>();
        const allScopes = this.store.memory.all(true);
        const scopes = new Map(allScopes.filter(scope => scope.agentType === agentType).map(scope => [scope.projectId, scope]));
        const byDirectory = new Map<string, string>();
        for (const peer of allScopes) {
            if (!peer.spaceIds.length || !this.store.matchesConnection(peer.connectionId)) continue;
            const key = directoryKey(peer.root, peer.projectId);
            if (key && !byDirectory.has(key)) byDirectory.set(key, peer.id);
        }
        const registered = this.store.rows('SELECT * FROM projects ORDER BY createdAt,rowid');
        for (const candidate of candidates) {
            const root = candidate.root ? resolve(candidate.root) : '';
            const project = candidate.workspaceFile || candidate.bindingUnavailable ? undefined : candidate.hostProjectId ? registered.find(project => project.id === sidebarKey(agentType, candidate.hostProjectId!))
                : registered.find(project => !sidebarProject(String(project.id)) && root === project.root);
            const scope = project && scopes.get(String(project.id));
            const key = !candidate.workspaceFile && !candidate.bindingUnavailable && directoryKey(root, candidate.hostProjectId ? sidebarKey(agentType, candidate.hostProjectId) : undefined);
            const peer = key && byDirectory.get(key);
            const binding = (scope && this.store.binding(scope.id)) ?? (peer ? this.store.binding(peer) : undefined);
            const foreign = binding?.spaceIds.length && !this.store.matchesConnection(binding.connectionId);
            projects.set(candidate.hostProjectId ?? candidate.workspaceKey ?? root, { ...candidate, root, ...(project ? { id: String(project.id) } : {}), ...(foreign ? { bindingStatus: 'other-connection' } : binding ? { spaceIds: binding.spaceIds, bindingStatus: binding.status } : {}) });
        }
        const result = [...projects.values()];
        return catalog ? result : result.sort((a, b) => a.root.localeCompare(b.root));
    }
    async bindProject(input: { name?: string; root?: string; spaceId?: string; spaceName?: string; agentType?: string; hostProjectId?: string; workspaceKey?: string; domain?: string }, contextToken?: string) {
        const requestedRoot = typeof input.root === 'string' ? input.root.trim() : '';
        const agentType = typeof input.agentType === 'string' ? input.agentType.trim() : '';
        const native = supportsSidebarProject(agentType) && typeof input.hostProjectId === 'string'
            ? this.store.sidebarCatalog(agentType)?.project(input.hostProjectId) : undefined;
        if (sidebarAgent(agentType) && !native) throw new Error(agentType==='codex-cli' ? 'Select a ChatGPT project' : 'Select an Antigravity project');
        if (agentType === 'workbuddy' && input.hostProjectId !== undefined && !native)
            throw new Error('Select a verified WorkBuddy project or group');
        if (agentType === 'grok-build' && requestedRoot.endsWith('.code-workspace'))
            throw new Error('Select a single-folder workspace in Grok Build');
        if (typeof input.workspaceKey === 'string' && ['grok-build', 'doubao-work', 'opencode-v1', 'opencode-v2'].includes(agentType)) {
            const catalog = await discoverProjectCatalog(agentType, { home: this.home });
            const workspace = catalog?.find(project => project.workspaceKey === input.workspaceKey);
            if (!workspace || workspace.workspaceFile || workspace.bindingUnavailable || workspace.root !== requestedRoot)
                throw new Error('Choose a project or workspace with a verified working directory');
        }
        const root = native ? native.root : requestedRoot;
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
        const known = this.store.memory.all().find(scope => scope.agentType === agentType && (projectKey ? scope.projectId === projectKey : scope.root === resolve(root)));
        const binding = known && this.store.binding(known.id);
        if (binding && binding.connectionId !== connectionId && binding.status !== 'unbound')
            throw new Error('A binding cannot switch cloud connections');
        const members = this.store.directoryBindings.members(root, projectKey);
        if (members.some(peer => this.store.binding(String(peer.id))?.status === 'creating')
            || this.automaticSpace.isManualCreation(projectKey || root || ''))
            throw Object.assign(new Error(creatingSpace), { uncertain: false });
        const targets = new Set(members.flatMap(row => {
            const association = this.store.binding(String(row.id));
            return association && this.store.matchesConnection(association.connectionId) ? association.spaceIds : [];
        }));
        if (targets.size >= 20 && (creating || !targets.has(value.trim())))
            throw new Error('A project cannot bind more than 20 Spaces');
        let spaceId: string | undefined;
        let spaceName = '';
        const finishCreation = creating ? this.automaticSpace.startManualCreation(projectKey || root || '') : undefined;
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
            const verified = native && this.store.sidebarCatalog(agentType)?.project(native.id);
            if (native && (!verified || verified.root !== native.root || verified.name !== native.name))
                throw new Error('Sidebar project changed; refresh the project list');
            const currentProject = current && this.store.projectIdentity(agentType, current.nativeSessionId);
            if (contextToken && (!current || supportsSidebarProject(agentType)
                && (currentProject === null || currentProject?.id !== native?.id)))
                throw new Error('The current user turn ended or project identity changed');
            if (this.config.revision !== revision)
                throw new Error('The cloud connection changed; rebind the project');
            const discoveredName = agentType === 'doubao-work' && this.projectCache.get(agentType)?.find(candidate => candidate.root === resolve(root))?.name;
            const target = spaceId;
            const alreadyShared = members.some(member => {
                const active = this.store.binding(String(member.id));
                return active && this.store.matchesConnection(active.connectionId) && active.spaceIds.includes(target);
            });
            const project = this.automatic.bind(known?.id, target, () => {
                if (!binding?.spaceIds.length && (alreadyShared || targets.size > 0)) {
                    const owner = native ? this.store.ensureSidebarProject(native, agentType) : this.store.projectForDirectory(root)
                        ?? this.store.createProject(basename(root) || root, root);
                    if (this.store.directoryBindings.inherit(this.store.memory.ensure(owner.id, agentType)) === 'conflict')
                        throw new Error('Existing Space bindings for this directory differ. Review the current project bindings before joining.');
                }
                const result = this.store.bindProject(discoveredName || name || basename(root) || root,
                    root, target, baseUrl, agentType, spaceName, !!contextToken, native);
                this.store.directoryBindings.attach(result.scopeId, target, spaceName);
                const trigger = creating && contextToken ? this.store.creation.get(contextToken) : undefined;
                if (trigger) this.store.creation.grantCreation(result.scopeId,target,trigger.nativeSessionId,trigger.nativeTurnId);
                return result;
            }, !alreadyShared);
            if (!creating) spaceName = this.store.spaces(project.scopeId).find(space => space.spaceId === target)?.name ?? '';
            this.wake();
            if (this.store.directoryBindings.includesDoubao(project.scopeId)) await this.doubao.configure();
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
    async createContext(request: CreationIdentity & RequestBudget) {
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
            const cwd = typeof input.nativeSessionId === 'string' && await this.codex.sessionDirectory(input.nativeSessionId);
            if (!cwd || this.closed) return empty;
            const startedAt = !this.store.memory.resolve(input.agentType, cwd, false, input.nativeSessionId) && ['session-start', 'turn-start'].includes(input.event)
                ? await this.codex.initializationStart(input.nativeSessionId, input.nativeTurnId) : undefined;
            input = { ...input, cwd, ...(startedAt ? { createdAt: startedAt } : {}) };
        }
        if (this.closed) return empty;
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
        await this.initializeNativeSpace(input, { deadlineAt, signal });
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
            if (this.background || identity.event === 'session-start') void this.spaceAccess.check();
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
        if (!name) return fail('CONTEXT_MISSING', 'This session does not have a verified project or directory');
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
    async mcpContext(context: unknown) {
        const token = this.mcpOwner(context);
        return token ? this.projectContext(token) : undefined;
    }
    async bindMcpContext(input: Parameters<PluginService['bindContext']>[0]) {
        if (!input || typeof input !== 'object' || Array.isArray(input) || input.agentType === 'doubao-work') return { context: '' };
        const verified = await this.bindContext('context' in input ? { ...input, context: this.mcpOwner(input.context) } : input);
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
    async bindContext(input: { agentType?: unknown; nativeSessionId?: unknown; nativeTurnId?: unknown; context?: unknown; answerId?: unknown }): Promise<{context: string; code?: string}> {
        const missing = { context: '' };
        if (!input || typeof input !== 'object' || Array.isArray(input)
            || Object.keys(input).some(key => !['agentType', 'nativeSessionId', 'nativeTurnId', 'context', 'answerId'].includes(key))) return missing;
        for (const key of ['agentType', 'nativeSessionId', 'nativeTurnId', 'context'] as const)
            if (key in input && (typeof input[key] !== 'string' || !(input[key] as string).trim())) return missing;
        if ('context' in input) {
            const identity = await this.projectContext(input.context);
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
        if (input.agentType === 'codex-cli') return this.codexToolContext(input.nativeSessionId, input.nativeTurnId);
        const current = this.store.row('SELECT token FROM create_contexts WHERE agentType=? AND nativeSessionId=? AND nativeTurnId=? AND current=1', input.agentType, input.nativeSessionId, input.nativeTurnId);
        const identity = current && await this.projectContext(current.token);
        return identity ? { context: identity.token } : missing;
    }
    private async codexToolContext(nativeSessionId: string, nativeTurnId: string) {
        // Rollout writes may trail the native tool callback. Never reserve an
        // unknown turn or borrow the current session when exact evidence is absent.
        for (let attempt = 0; attempt < 30 && !this.closed; attempt++) {
            const source = await this.codex.toolTurn(nativeSessionId, nativeTurnId);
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
                await this.codex.flush(true);
                const known = this.store.contextForCodex(nativeSessionId, nativeTurnId);
                if (known && (this.store.session(known.sessionId)?.currentTurnId !== known.conversationId
                    || this.store.row('SELECT completedAt FROM turns WHERE id=?', known.conversationId)?.completedAt)) return { context: '' };
                const receipt = await this.createContext({ agentType: 'codex-cli', nativeSessionId, nativeTurnId,
                    cwd: source.cwd, event: 'turn-start', createdAt: source.startedAt });
                const identity = receipt.createContext && await this.projectContext(receipt.createContext);
                return { context: identity ? identity.token : '' };
            }
            if (attempt < 29) await delay(60);
        }
        return { context: '' };
    }
    async projectContext(token: unknown) {
        if (typeof token !== 'string') return;
        const identity = this.store.creation.get(token);
        if (identity && !this.store.memory.configured(identity.agentType)) return;
        if (identity?.agentType === 'codex-cli') {
            if (!await this.codex.toolTurn(identity.nativeSessionId, identity.nativeTurnId)) return;
            // Another request can advance or close the token during source IO.
            return this.store.creation.get(token);
        }
        if (identity?.agentType !== 'doubao-work') return identity;
        if (await this.doubao.verifies(identity)) return this.store.creation.get(token);
    }
    private dialogProject(context: CreationContext): { root: string; name: string; hostProjectId?: string } {
        const native = this.store.projectIdentity(context.agentType, context.nativeSessionId);
        if (native) return { root: native.root, name: native.name, hostProjectId: native.id };
        if (native === null) return { root: context.cwd, name: '' };
        const root = resolve(context.cwd);
        const project = this.store.projectForDirectory(root);
        return { root, name: project?.name ?? (basename(root) || root) };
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
        if (!name) return fail('CONTEXT_MISSING', 'This session does not have a verified project or directory');
        const scope = this.store.memory.all().find(item => item.agentType === context.agentType &&
            (hostProjectId ? item.projectId === sidebarKey(context.agentType, hostProjectId) : !sidebarProject(item.projectId) && item.root === resolve(root)));
        const binding = scope && this.store.binding(scope.id);
        if (binding && binding.connectionId !== connectionIdentity(this.config.value) && binding.status !== 'unbound')
            return fail('UNAVAILABLE', 'A binding cannot switch cloud connections');
        if (scope && binding?.spaceIds.includes(spaceId)) {
            try { await this.spaceAccess.require(spaceId); }
            catch (error) { return fail('UNAVAILABLE', this.error(error)); }
            const current = await this.projectContext(input.context);
            const currentProject = current && this.store.projectIdentity(context.agentType, current.nativeSessionId);
            if (!current || supportsSidebarProject(context.agentType) && (currentProject === null || currentProject?.id !== hostProjectId)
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
        const { agentType, root, spaces, projectKey, members } = this.localProjectSpaces(context);
        const pending = members.some(member => this.store.binding(String(member.id))?.status === 'creating');
        let notice: string | undefined;
        if (pending || this.automaticSpace.isManualCreation(projectKey || root || '')) notice = creatingSpace;
        else if (this.store.directoryBindings.conflict(members.map(row => String(row.id))))
            notice = 'Existing Agent bindings for this directory differ. Review the Space list and explicitly remove unwanted bindings before sharing.';
        return { ok: true, status: spaces.length ? 'FOUND' : 'EMPTY', data: { agentType, root, spaces, ...(notice ? { notice } : {}) }, error: null };
    }
    private localProjectSpaces(context: CreationContext) {
        const project = this.dialogProject(context);
        const projectKey = project.hostProjectId ? sidebarKey(context.agentType, project.hostProjectId) : undefined;
        let root = projectKey ? project.root : resolve(project.root);
        if (!projectKey && !this.store.row('SELECT id FROM projects WHERE root=?', root)) {
            try { root = realpathSync(root); } catch { /* Keep the host's absolute path when the directory is unavailable. */ }
        }
        const members = project.name ? this.store.directoryBindings.members(root, projectKey) : [];
        const bindings = this.store.rows(`SELECT objectId AS scopeId,spaceId,name,status FROM bindings
            WHERE objectId IN (SELECT value FROM json_each(?)) AND spaceId IS NOT NULL
            AND (? IS NULL OR connectionId=?) ORDER BY rowid`,
            JSON.stringify(members.map(member => member.id)), connectionError(this.config.value) ? null : this.store.connectionId(), this.store.connectionId());
        const unique = new Map<string, { spaceId: string; name: string }>();
        for (const binding of bindings) {
            const spaceId = String(binding.spaceId), name = String(binding.name);
            if (!unique.has(spaceId) || !unique.get(spaceId)!.name && name) unique.set(spaceId, { spaceId, name });
        }
        return { agentType: context.agentType, root, projectKey, members, bindings, spaces: [...unique.values()] };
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
            this.store.db.exec('SAVEPOINT unbind_directory');
            try {
                for (const binding of bindings.filter(item => item.spaceId === spaceId))
                    this.store.unbind(String(binding.scopeId), spaceId);
                this.store.db.exec('RELEASE unbind_directory');
            } catch (error) {
                this.store.db.exec('ROLLBACK TO unbind_directory; RELEASE unbind_directory');
                throw error;
            }
            this.automatic.bindingChanged();
            this.wake();
            if (bindings.some(binding => this.store.memory.get(String(binding.scopeId))?.agentType === 'doubao-work'))
                void this.doubao.configure().catch(error => this.diagnostic(error));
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
    replaceSpace(scopeId: string, from: string, to: string, name: string) {
        const scope = this.store.memory.get(scopeId);
        if (!scope?.spaceIds.includes(from) || from === to || !this.store.matchesConnection(scope.connectionId))
            throw new Error('The Space binding to replace has changed');
        const alreadyBound = scope.spaceIds.includes(to);
        this.automatic.bind(scopeId, to, () => {
            this.store.directoryBindings.remove(scopeId, from);
            const binding = this.store.bind(scopeId, to, this.config.value.baseUrl, name, true);
            this.store.directoryBindings.attach(scopeId, to, name);
            return binding;
        });
        this.automatic.bindingChanged();
        this.wake();
        if (this.store.directoryBindings.includesDoubao(scopeId)) void this.doubao.configure().catch(error => this.diagnostic(error));
        return {
            spaces: this.store.spaces(scopeId),
            uploadStartsNextTurn: !alreadyBound,
            historyBackfillScheduled: !alreadyBound && !!this.store.row(
                `SELECT 1 FROM auto_history_jobs j JOIN bindings b ON b.objectId=j.scopeId AND b.spaceId=j.spaceId AND b.boundAt=j.cutoff
                WHERE j.scopeId=? AND j.spaceId=? AND j.phase IN ('scan','upload')`, scopeId, to),
        };
    }
    /** Only the interactive entry point may run lifecycle operations or retrieval. */
    async event(input: AgentEvent): Promise<EventResult> {
        const {userInput,deadlineAt,...event} = input;
        const empty = {sessionId:'',conversationId:null,context:'',overview:''};
        if (this.closed || event.agentType==='doubao-work' || !await this.activation(event)) return empty;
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
        if (event.agentType==='qwenwork-cn' && event.event==='turn-end' && event.nativeTurnId)
            this.store.creation.observe({...event,createdAt:isoTime(object(event.raw).createdAt)});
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
        const retrieved = await this.retrievedContext(event,result,userInput,deadlineAt);
        return {...retrieved,overview:this.overview(this.store.session(session.id)!)};
    }

    async recoverTrace(event: AgentEvent): Promise<boolean> {
        if (this.closed || event.event==='session-start' || !await this.activation(event)) return false;
        return !!await this.persistCapture(event,false);
    }

    private async persistCapture(event: AgentEvent, live: boolean, deadlineAt?: number) {
        if (!event.agentType || !event.nativeSessionId || !event.cwd) throw new Error('Reliable session identity or working directory is missing');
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
            this.spaceAccess.blocked(id) || (this.background && !this.spaceAccess.allowed(id)))) return null;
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
        const cwd = known ? String(known.cwd) : event.agentType === 'codex-cli' ? await this.codex.sessionDirectory(event.nativeSessionId) : event.cwd;
        const scope = known ? this.store.memory.forSession(this.store.session(String(known.id))!)
            : parent ? this.store.memory.get(String(parent.objectId)) : cwd ? this.store.memory.resolve(event.agentType, cwd, true, event.nativeSessionId) : undefined;
        if (!scope?.spaceIds.length || !this.store.matchesConnection(scope.connectionId)) return empty;
        const profile = profiles.find(item => item.agentId === event.agentType);
        if (profile && cwd) this.store.creation.observe({ agentType: event.agentType, nativeSessionId: event.nativeSessionId, cwd, event: 'session-start', parentNativeSessionId: event.parentNativeSessionId });
        this.store.db.prepare('UPDATE create_hosts SET overviewDelivered=0 WHERE agentType=? AND nativeSessionId=?').run(event.agentType, event.nativeSessionId);
        this.store.db.prepare('UPDATE sessions SET overviewDelivered=0 WHERE agentType=? AND nativeSessionId=?').run(event.agentType, event.nativeSessionId);
        await Promise.all(scope.spaceIds.map(spaceId => this.refreshOverview(scope.id, spaceId, budget)));
        if (this.closed || !this.store.matchesConnection(scope.connectionId) || this.store.memory.get(scope.id)?.enabledAt !== scope.enabledAt
            || supportsSidebarProject(event.agentType) && this.store.memory.resolve(event.agentType, event.cwd, true, event.nativeSessionId, event.parentNativeSessionId)?.id !== scope.id) return empty;
        const session = known ? this.store.session(String(known.id)) : undefined;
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
        const inherited = this.store.directoryBindings.peers(objectId).some(peer => this.store.binding(peer)?.spaceIds.includes(spaceId));
        const result = this.automatic.bind(objectId, spaceId, () => {
            if (this.store.directoryBindings.inherit(objectId) === 'conflict')
                throw new Error('Existing Space bindings for this directory differ. Review the current project bindings before joining.');
            const binding = this.store.bind(objectId, spaceId, this.config.value.baseUrl);
            this.store.directoryBindings.attach(objectId, spaceId);
            return binding;
        }, !inherited);
        this.wake();
        if (this.store.directoryBindings.includesDoubao(objectId)) await this.doubao.configure();
        return { ...result, overview: this.cachedOverview(objectId) };
    }
    unbind(scopeId: string, spaceId: string) {
        const binding = this.store.binding(scopeId);
        if (binding && !connectionError(this.config.value) && !this.store.matchesConnection(binding.connectionId))
            throw new Error('Switch back to the original cloud connection to manage this binding');
        this.store.db.exec('SAVEPOINT unbind_project');
        let result;
        try {
            result = this.store.directoryBindings.remove(scopeId, spaceId);
            this.store.db.exec('RELEASE unbind_project');
        } catch (error) {
            this.store.db.exec('ROLLBACK TO unbind_project; RELEASE unbind_project');
            throw error;
        }
        this.automatic.bindingChanged();
        this.wake();
        if (this.store.directoryBindings.includesDoubao(scopeId)) void this.doubao.configure();
        return result;
    }
    add(input: Record<string, unknown>) { return addMemory(this, input); }
    private async searchTurn(input: { context?: string; sessionId?: string; conversationId?: string }) {
        if (input.context !== undefined) {
            if (input.sessionId !== undefined || input.conversationId !== undefined) return;
            const identity = await this.projectContext(input.context);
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
    }): Promise<SearchResult> {
        const fail = (status: SearchStatus, message: string): SearchResult => ({ ok: false, status, data: null, error: { message } });
        const { query } = input;
        if (typeof query !== 'string' || !query.trim())
            return fail('INVALID_QUERY', 'Query must not be empty');
        if (this.spaceAccess.inFlight && !await this.spaceAccess.settle())
            return fail('UNAVAILABLE', 'Cloud connection changed during the request');
        if (input.context !== undefined && input.sessionId === undefined && input.conversationId === undefined) {
            const identity = await this.projectContext(input.context);
            if (!identity) return fail('CONTEXT_MISSING', 'The current host identity has expired');
            if (!contextScope(this, identity)?.spaceIds.length) {
                const result = await personalMemory(this, { command: 'search', input: { ...input.options, query }, context: input.context });
                if (!result.ok) return { ok:false, data:null, error:result.error,
                    status:result.status === 'CONTEXT_MISSING' || isCloudStatus(result.status) ? result.status : 'UNAVAILABLE' };
                const content = String(object(result.data).content ?? '');
                return { ok: true, status: content ? 'FOUND' : 'EMPTY', data: { content }, error: null };
            }
        }
        if (input.options && Object.keys(input.options).length)
            return fail('INVALID_QUERY', 'Extended project-search arguments are not yet supported');
        const turn = await this.searchTurn(input);
        if (!turn || !this.store.validContext(turn.sessionId, turn.conversationId))
            return fail('CONTEXT_MISSING', 'Invalid current session or turn identity');
        const session = this.store.session(turn.sessionId)!;
        const scope = this.store.memory.forSession(session);
        if (!scope) return fail('UNAVAILABLE', 'Memory is not enabled for the current Agent and project');
        const assertSnapshot = bindingSnapshot(this, scope);
        const assertBindings = () => {
            assertSnapshot();
            if (supportsSidebarProject(session.agentType) && this.store.memory.forSession(session)?.id !== scope.id)
                throw new ReadFailure(failure('NOT_BOUND', 'Project scope changed'));
        };
        try {
            throwIfExpired(input.deadlineAt);
            if (this.spaceAccess.inFlight) await this.spaceAccess.settle();
            assertBindings();
            const beforeSend = async () => {
                if (this.spaceAccess.inFlight) await this.spaceAccess.settle();
                const current = await this.searchTurn(input);
                if (current?.sessionId !== turn.sessionId || current.conversationId !== turn.conversationId
                    || !this.store.validContext(turn.sessionId, turn.conversationId))
                    throw new ReadFailure(failure('CONTEXT_MISSING', 'The current host identity has expired'));
                assertBindings();
            };
            const { content } = await this.cloud.call<{ content: string }>('search/memory', { user_id: this.config.value.userId, query, space_ids: scope.spaceIds, include_memory_view: ['detail_factual', 'preference', 'tool_memory', 'skill', 'profile', 'event', 'project'] }, this.cloudContext(session, { conversationId: turn.conversationId }), { deadlineAt: input.deadlineAt, beforeSend });
            if (this.spaceAccess.inFlight) await this.spaceAccess.settle();
            throwIfExpired(input.deadlineAt);
            assertBindings();
            this.store.recall(session.id, turn.conversationId, 'search', query, content, 'returned');
            return { ok: true, status: content ? 'FOUND' : 'EMPTY', data: { content }, error: null };
        }
        catch (error) {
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
        this.automatic.expireSessions();
        const pressure = this.store.captureCapacity().usedBytes >= trimThreshold;
        const maxId = pressure ? Number(this.store.row('SELECT max(id) AS id FROM traces')?.id ?? 0) : 0;
        while (!this.closed && this.store.expireLiveTraces(this.deliveries)) await yieldToIO();
        if (this.closed) return;
        this.store.pruneMetadata();
        if (Date.now() >= this.nextRecallCleanup) {
            this.nextRecallCleanup = Date.now() + 60 * 60 * 1000;
            await pruneRecallFiles(this.recallDirectory);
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
        for (let pass = 0; pass < 20 && !this.closed; pass++) {
            await this.upload();
            if (this.closed) return;
            if (!this.preparing && !this.historyReady()) break;
            await this.prepareHistory();
        }
    }
    private historyReady() {
        return !this.closed && !this.preparing && !this.spaceAccess.inFlight && !connectionError(this.config.value)
            && !!this.automatic.next(this.sendingTo);
    }
    private prepareHistory(): Promise<void> {
        if (this.preparing) return this.preparing;
        const job = this.automatic.next(this.sendingTo);
        if (!job) return Promise.resolve();
        this.preparing = this.automatic.advance(job).finally(() => { this.preparing = null; });
        return this.preparing;
    }
    private upload(): Promise<void> {
        if (this.uploading) return this.uploading;
        this.uploading = this.uploadDue().finally(() => { this.uploading = null; });
        return this.uploading;
    }
    private async uploadDue() {
        if (this.closed) return;
        this.refreshAgentConfiguration();
        this.deliveries.settleAccepted();
        this.deliveries.expire();
        if (connectionError(this.config.value)) return;
        this.liveQueued = true;
        // Claim only the next batch. After each receipt recheck access and prefer
        // newly queued live turns to unsent history, including during a rebind.
        for (let sent = 0; sent < 20; sent++) {
            if (this.spaceAccess.inFlight && !await this.spaceAccess.settle()) break;
            if (this.closed || connectionError(this.config.value)) break;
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
            this.sendingTo = { scopeId: scope.id, spaceId: String(delivery.spaceId) };
            try { await this.sendDelivery(delivery); }
            finally { this.sendingTo = undefined; }
            await yieldToIO();
        }
    }
    private async sendDelivery(delivery: Record<string, any>) {
        const attempts = Number(delivery.attempts) + 1;
        const userId = delivery.userId ?? this.config.value.userId;
        this.deliveries.update(delivery, { status: 'sending', attempts, userId });
        try {
            const data = await this.cloud.call<{ success: boolean; task_id?: string; status?: string }>('add/message',
                this.deliveries.request(String(delivery.sessionId), String(delivery.spaceId), JSON.parse(String(delivery.messages)), userId),
                this.deliveryContext(delivery), { beforeSend: async () => {
                    const session = this.store.session(String(delivery.sessionId));
                    if (session && supportsSidebarProject(session.agentType) && this.store.memory.forSession(session)?.id !== delivery.objectId)
                        throw Object.assign(new Error('会话所属项目与上传目标不一致，保留原快照'), { projectChanged: true, uncertain: false });
                } });
            if (data.success !== true || typeof data.task_id !== 'string' || !data.task_id.trim()) throw Object.assign(new Error('上传缺少接收确认或task_id'), { uncertain: true });
            this.uploadThrottle = undefined;
            this.deliveries.update(delivery, { status: 'accepted', taskId: data.task_id, processingStatus: null, nextRunAt: 0, error: null });
        } catch (error) {
            const failure = error as { projectChanged?: boolean; uncertain?: boolean; retryAfterMs?: number; httpStatus?: number; businessCode?: string | number };
            if (failure.projectChanged) {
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
                this.deliveries.update(delivery, { status: 'blocked', nextRunAt: 0, error: limitError });
                return;
            }
            const delay = retryDelay(attempts, failure.retryAfterMs);
            this.deliveries.update(delivery, { status: failure.uncertain ? 'blocked' : 'pending', nextRunAt: Date.now() + delay, error: this.error(error) });
        }
    }

    error(error: unknown) { const message = error instanceof Error ? error.message : String(error); return this.config.value.apiKey ? message.replaceAll(this.config.value.apiKey, '[REDACTED]') : message; }
}
