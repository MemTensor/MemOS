import { setImmediate as yieldToIO } from 'node:timers/promises';
import { realpathSync } from 'node:fs';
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
import { basename, dirname, isAbsolute, join, resolve, sep } from 'node:path';
import { Configuration, connectionError, connectionIdentity } from '../config/config.ts';
import { Store, type Session } from '../storage/store.ts';
import { CloudClient, type CloudContext } from '../cloud/client.ts';
import { PersonalCloud } from '../cloud/personal.ts';
import { contextScope, personalMemory } from './personal.ts';
import { topicContent, overviewText, identifiers } from '../recall/format.ts';
import type { AgentEvent, EventResult } from '../adapters/types.ts';
import { CodexCapture, type CodexCaptureOptions } from './codex-capture.ts';
import { AutomaticHistory } from './automatic-history.ts';
import { AutomaticSpace } from './automatic-space.ts';
import { addMemory } from './add.ts';
export type { AddResult } from './add.ts';
import { HistoryService } from './history.ts';
import { Deliveries, retryDelay } from '../storage/deliveries.ts';
import { migrateUserId } from '../storage/user-id-migration.ts';
import { discoverProjects, type Project } from '../adapters/projects.ts';
import { adapterInstalled, installAdapter, listInstalledAgents, uninstallAdapter } from '../adapters/installer.ts';
import { profiles } from '../adapters/registry.ts';
import { codexAuthorization } from '../adapters/codex-cli/authorization.ts';
import type { CreationContext, CreationIdentity } from '../storage/create-contexts.ts';
export type SearchStatus = 'FOUND' | 'EMPTY' | 'INVALID_QUERY' | 'CONTEXT_MISSING' | 'UNAVAILABLE';
export interface SearchResult {
    ok: boolean;
    status: SearchStatus;
    data: { content: string } | null;
    error: {
        message: string;
    } | null;
}
export interface CreateResult {
    ok: boolean;
    status: 'CREATED' | 'INVALID_INPUT' | 'CONTEXT_MISSING' | 'UNAVAILABLE' | 'CREATE_UNCERTAIN' | 'BINDING_FAILED';
    data: { spaceId: string; spaceName: string; agentType: string; root: string; projectId: string; scopeId: string; uploadStartsNextTurn: true; overview: string | null } | null;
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
    data: { agentType: string; root: string; spaces: { spaceId: string; name: string }[] } | null;
    error: { message: string } | null;
}
export interface UnbindResult {
    ok: boolean;
    status: 'UNBOUND' | 'NOT_BOUND' | 'INVALID_INPUT' | 'CONTEXT_MISSING' | 'UNAVAILABLE';
    data: { agentType: string; root: string; spaceId: string; name: string; spaces: { spaceId: string; name: string }[] } | null;
    error: { message: string } | null;
}
export class PluginService {
    store: Store;
    config: Configuration;
    cloud: CloudClient;
    personal: PersonalCloud;
    private syncing: Promise<void> | null = null;
    private capturing: Promise<void> | null = null;
    private lastStorageStatus: ReturnType<Store['captureCapacity']>['status'] = 'ok';
    private uploading: Promise<void> | null = null;
    private sendingTo?: {scopeId:string; spaceId:string};
    private timer?: NodeJS.Timeout;
    private pruning?: Promise<void>;
    private captureTimer?: NodeJS.Timeout;
    private fallbackTimer?: NodeJS.Timeout;
    private scheduledAt = Infinity;
    private background = false;
    private rerun = false;
    private stopping: Promise<void> | null = null;
    private overviewLoads = new Map<string, Promise<void>>();
    private closed = false;
    readonly codex: CodexCapture;
    readonly claude: ClaudeCapture;
    readonly cursor: CursorCapture;
    readonly copilot: CopilotCapture;
    readonly prime: PrimeCapture;
    readonly doubao: DoubaoRuntime;
    readonly history: HistoryService;
    readonly deliveries: Deliveries;
    private readonly automatic: AutomaticHistory;
    private readonly automaticSpace: AutomaticSpace;
    private preparing: Promise<void> | null = null;
    private liveQueued = true;
    private historyUploads = new Map<string, { steps: AsyncGenerator<string | number>; error?: string; batchId?: string; waitingBytes?: number }>();
    private projectCache = new Map<string, Project[]>();
    private projectLoads = new Map<string, Promise<Project[]>>();
    private home?: string;
    private creations = new Map<string, Promise<CreateResult>>();
    constructor(dataDir: string, options: CodexCaptureOptions & { home?: string } = {}) {
        this.home = options.home;
        this.config = new Configuration(dataDir, { home: options.home }); this.store = new Store(join(dataDir, 'memory.sqlite'), this.config, options.home); this.cloud = new CloudClient(this.config, failure => this.store.cloudDiagnostics.record(failure));
        this.personal = new PersonalCloud(this.config);
        this.claude = new ClaudeCapture(this.store);
        this.cursor = new CursorCapture(this.store, options.home);
        this.copilot = new CopilotCapture(this.store);
        this.doubao = new DoubaoRuntime(this.store, options.home, identity => this.initializeNativeSpace(identity));
        this.prime = new PrimeCapture(this.store, options.home, identity => this.initializeNativeSpace(identity));
        this.codex = new CodexCapture(this.store, options); this.history = new HistoryService(this.store, options); this.deliveries = new Deliveries(this.store);
        migrateUserId(this.store, this.config);
        this.automatic = new AutomaticHistory(this.store, this.history, this.deliveries, options);
        this.automaticSpace = new AutomaticSpace(this.store, this.cloud, this.automatic, options.home);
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
    stop(drained?: Promise<unknown>): Promise<void> {
        if (this.stopping) return this.stopping;
        this.closed = true;
        clearTimeout(this.timer); clearInterval(this.captureTimer); clearInterval(this.fallbackTimer);
        this.cloud.close();
        this.personal.close();
        this.automatic.close(); this.doubao.close(); this.history.close(); this.claude.close(); this.cursor.close(); this.copilot.close(); this.prime.close(); this.codex.close();
        const work = [drained, this.syncing, this.capturing, this.uploading, this.preparing, this.pruning, ...this.overviewLoads.values(), ...this.automaticSpace.close()].filter(Boolean);
        if (!work.length) { this.store.close(); return this.stopping = Promise.resolve(); }
        return this.stopping = Promise.allSettled(work).then(() => { this.store.close(); });
    }
    start() {
        if (this.background || this.closed) return;
        this.refreshAgentConfiguration();
        this.background = true;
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
        at ??= this.deliveries.nextRun(this.uploading ? [] : ['pending']);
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
        if (storage.status !== this.lastStorageStatus) {
            process.stderr.write(`[memos-project-memory] capture storage ${storage.status}: database+WAL=${storage.bytes}, available=${storage.availableBytes} bytes\n`);
            if (this.lastStorageStatus === 'stopped' && storage.status !== 'stopped') void this.doubao.configure();
            this.lastStorageStatus = storage.status;
        }
        if (storage.status === 'stopped') return;
        this.capturing = (async () => {
            for (const capture of [this.claude, this.cursor, this.copilot, this.prime]) {
                if (this.closed) return;
                await capture.flush();
            }
            if (!this.closed) await this.captureCodex();
        })().finally(() => { this.capturing = null; });
        return this.capturing;
    }
    async captureCodex(forceDiscovery = false) {
        if (this.closed) return;
        this.refreshAgentConfiguration();
        await this.codex.flush(forceDiscovery);
        if (!this.closed) await this.refreshSessionTitles();
    }
    async refreshSessionTitles() {
        this.doubao.refreshSessionTitles();
        for (const agentType of ['codex-cli', 'deepseek-harness', 'workbuddy']) {
            const sessions = this.store.rows('SELECT id,nativeSessionId,cwd,objectId FROM sessions WHERE agentType=?', agentType)
                .filter(row => this.store.memory.forSession({agentType, objectId: String(row.objectId)}))
                .map(row => ({id: String(row.id), nativeSessionId: String(row.nativeSessionId), cwd: String(row.cwd), objectId: String(row.objectId)}));
            if (!sessions.length) continue;
            let directory = agentType === 'codex-cli' && this.codex.roots[0] ? dirname(this.codex.roots[0]) : undefined;
            if (agentType === 'workbuddy') {
                if (!await adapterInstalled(workbuddyProfile, {home:this.home})) continue;
                directory = await workbuddyConfigDir(this.home);
            }
            const titles = await readSessionTitles(agentType, directory, sessions);
            if (this.closed) return;
            for (const session of sessions) {
                const title = titles.get(session.nativeSessionId);
                if (title && this.store.memory.forSession({agentType, objectId:session.objectId}))
                    this.store.setSessionTitle(session.id, title.title, title.titleRevision);
            }
        }
    }
    configure(value: Parameters<Configuration['update']>[0]) {
        const previous = connectionIdentity(this.config.value);
        const result = this.config.update(value);
        if (connectionIdentity(this.config.value) !== previous) {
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
        if (input.agentType === 'codex-cli') return this.codex.activation(input);
        const known = input.nativeSessionId && this.store.row('SELECT id FROM sessions WHERE agentType=? AND nativeSessionId=?', input.agentType, input.nativeSessionId);
        if (known) return !!this.store.memory.forSession(this.store.session(String(known.id))!);
        const parent = input.parentNativeSessionId && this.store.row('SELECT id FROM sessions WHERE agentType=? AND nativeSessionId=?', input.agentType, input.parentNativeSessionId);
        return parent ? !!this.store.memory.forSession(this.store.session(String(parent.id))!) : !!this.store.memory.resolve(input.agentType, input.cwd);
    }
    state() {
        const state = this.store.state();
        const sessions = state.sessions.filter(session => this.visibleSession(String(session.id)));
        const ids = new Set(sessions.map(session => session.id));
        return { ...state, deliveryCapacity: this.deliveries.queueUsage(), captureCapacity: this.store.captureCapacity(), sessions, batches: state.batches.filter(batch => ids.has(batch.sessionId)), recalls: state.recalls.filter(recall => ids.has(recall.sessionId)), bindings: this.bindingState() };
    }
    bindingState() {
        return this.store.memory.all().map(scope => {
            const configured = this.store.memory.configured(scope.agentType);
            if (scope.spaceIds.length) void this.history.refresh(scope.id).catch(() => {});
            const pending = this.deliveries.historyPending(scope.id, this.history.catalog(scope.id));
            const queued = this.deliveries.historyRunning(scope.id);
            const job = this.historyUploads.get(scope.id);
            const automatic = this.automatic.status(scope.id);
            const busy = !!job && !job.error || queued || automatic.some(task => task.phase === 'scan' || task.phase === 'upload');
            const unavailable = !configured ? 'Agent 接入已断开' : pending || busy
                ? this.config.value.paused ? '上传已暂停，请在概览或设置中恢复上传'
                    : connectionError(this.config.value) ? connectionError(this.config.value)
                    : scope.connectionId !== connectionIdentity(this.config.value) ? '绑定空间的云连接与当前配置不一致' : undefined
                : undefined;
            const uploading = !unavailable && busy;
            const uploadError = unavailable || job?.error || (!uploading ? this.deliveries.historyError(scope.id) : undefined);
            const scan = this.history.status(scope.id);
            return { ...scope, configured, active: configured && !!scope.enabledAt && scope.spaceIds.length > 0 && scope.connectionId === connectionIdentity(this.config.value), history: { ...scan, automatic, pending, uploadError, historyUploadConfirmCount: this.config.value.historyUploadConfirmCount,
                uploading, canUpload: !!scope.spaceIds.length && scan.status === 'ready' && pending > 0 && !busy && !unavailable } };
        });
    }
    sessionPage(projectId: string | null, page: number, size: number) {
        if (projectId && !this.store.row('SELECT id FROM projects WHERE id=?', projectId)) return undefined;
        const sessions = this.store.orderedSessions().filter(session =>
            (projectId ? session.projectId === projectId : !session.projectId) && this.visibleSession(String(session.id)));
        return { projectId, sessions: sessions.slice((page - 1) * size, page * size), total: sessions.length, page, size };
    }
    markContextDelivered(input: { sessionId?: unknown; agentType?: unknown; nativeSessionId?: unknown }) {
        const session = this.store.session(String(input.sessionId ?? ''));
        if (session && this.store.memory.forSession(session)) {
            this.store.markContextDelivered(session.id);
        } else if (typeof input.agentType === 'string' && typeof input.nativeSessionId === 'string') {
            const host = this.store.row('SELECT cwd FROM create_hosts WHERE agentType=? AND nativeSessionId=?', input.agentType, input.nativeSessionId);
            if (host && this.store.memory.resolve(input.agentType, String(host.cwd)))
                this.store.markHostContextDelivered(input.agentType, input.nativeSessionId);
        }
    }
    visibleSession(id: string) {
        const session = this.store.session(id);
        return !!session && (!!this.store.binding(session.objectId)
            || !!this.store.row('SELECT 1 FROM capture_windows WHERE scopeId=? LIMIT 1', session.objectId)
            || !!this.store.row('SELECT 1 FROM batches WHERE sessionId=? AND uploaded=1 LIMIT 1', id));
    }
    async uploadHistory(scopeId: string) {
        this.store.requireCaptureSpace();
        const running = this.historyUploads.get(scopeId);
        if (running && !running.error) return this.sync();
        const scope = this.store.memory.get(scopeId);
        if (!scope?.spaceIds.length) throw new Error('当前 Agent 与项目尚未绑定 Space');
        if (scope.connectionId !== connectionIdentity(this.config.value)) throw new Error('空间所属云连接与当前配置不一致');
        if (this.automatic.status(scopeId).some(task => task.phase === 'scan' || task.phase === 'upload')) throw new Error('当前绑定的历史记录正在自动上传');
        if (this.history.status(scopeId).status !== 'ready') throw new Error('请等待历史扫描完成');
        const targets = new Map(scope.spaceIds.map(id => [id, this.store.row('SELECT boundAt FROM bindings WHERE objectId=? AND spaceId=? AND baseUrl=?', scopeId, id, scope.baseUrl)?.boundAt]));
        const steps = this.historyUploadSteps(scopeId, targets);
        const job: {steps: AsyncGenerator<string | number>; error?: string; batchId?: string; waitingBytes?: number} = {steps};
        this.historyUploads.set(scopeId, job);
        await this.sync();
        if (job.error) throw new Error(job.error);
    }
    private async *historyUploadSteps(scopeId: string, targets: Map<string, unknown>) {
        const baseUrl = this.store.memory.get(scopeId)!.baseUrl;
        const sessions = this.history.materializeSessions(scopeId);
        try {
            while (true) {
                const current = [...targets].filter(([id, boundAt]) => typeof boundAt === 'string' && this.store.row('SELECT boundAt FROM bindings WHERE objectId=? AND spaceId=? AND baseUrl=?', scopeId, id, baseUrl)?.boundAt === boundAt).map(([id]) => id);
                if (!current.length) return;
                const next = await sessions.next();
                if (next.done) return;
                yield* this.deliveries.historyBatches(scopeId, current, next.value);
            }
        } finally { await sessions.return(undefined); }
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
                const upload = this.historyUploads.get(scope.id);
                if (upload) {
                    this.historyUploads.delete(scope.id);
                    void upload.steps.return(undefined).catch(error => this.diagnostic(error));
                }
            } else if (!open && scope.spaceIds.length && this.store.matchesConnection(scope.connectionId)) {
                this.store.memory.activate(scope.id, time);
                this.store.db.prepare('UPDATE bindings SET captureStartsAt=? WHERE objectId=?').run(time, scope.id);
            }
        }
        this.automatic.bindingChanged();
    }
    async changeAdapter(id: string, uninstall: boolean, skillDirectory?: string) {
        const result = await (uninstall ? uninstallAdapter : installAdapter)(id, { home: this.home, skillDirectory });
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
        if (refresh || !this.projectCache.has(agentType)) {
            let loading = this.projectLoads.get(agentType);
            if (!loading) {
                loading = discoverProjects(agentType, { home: this.home }).then(found => {
                    if (agentType === 'doubao-work') {
                        this.store.memory.syncDoubaoNames(found);
                        this.projectCache.set(agentType, found);
                        return found;
                    }
                    const prior = this.projectCache.get(agentType) ?? [];
                    const merged = new Map(prior.map(project => [project.root, project]));
                    for (const project of found) merged.set(project.root, project);
                    const projects = [...merged.values()]; this.projectCache.set(agentType, projects); return projects;
                }).finally(() => this.projectLoads.delete(agentType));
                this.projectLoads.set(agentType, loading);
            }
            await loading;
        }
        const candidates = [...this.projectCache.get(agentType)!];
        if (agentType !== 'doubao-work') {
            for (const session of this.store.rows('SELECT s.cwd,t.name FROM sessions s JOIN tasks t ON t.id=s.taskId WHERE s.agentType=? ORDER BY s.createdAt', agentType))
                candidates.push({ name: String(session.name), root: String(session.cwd) });
            for (const project of this.store.rows('SELECT p.name,p.root FROM projects p JOIN project_agents a ON a.projectId=p.id WHERE a.agentType=? ORDER BY p.createdAt', agentType))
                candidates.push({ name: String(project.name), root: String(project.root) });
        }
        const projects = new Map<string, { name: string; root: string; id?: string; spaceIds?: string[]; bindingStatus?: string }>();
        const scopes = new Map(this.store.memory.all().filter(scope => scope.agentType === agentType).map(scope => [scope.projectId, scope]));
        const registered = this.store.rows('SELECT * FROM projects ORDER BY length(root) DESC,createdAt,rowid');
        for (const candidate of candidates) {
            const directory = resolve(candidate.root);
            const project = registered.find(project => directory === project.root || !['prime-agent','doubao-work'].includes(agentType) && directory.startsWith(String(project.root).endsWith(sep) ? String(project.root) : String(project.root) + sep));
            const root = project ? String(project.root) : directory;
            const scope = project && scopes.get(String(project.id));
            const binding = scope ? this.store.binding(scope.id) : undefined;
            projects.set(root, { name: project && agentType !== 'doubao-work' ? String(project.name) : candidate.name, root, ...(project ? { id: String(project.id) } : {}), ...(binding ? { spaceIds: binding.spaceIds, bindingStatus: binding.status } : {}) });
        }
        return [...projects.values()].sort((a, b) => a.root.localeCompare(b.root));
    }
    async bindProject(input: { name?: string; root?: string; spaceId?: string; spaceName?: string; agentType?: string; domain?: string }, contextToken?: string) {
        const root = typeof input.root === 'string' ? input.root.trim() : '';
        const agentType = typeof input.agentType === 'string' ? input.agentType.trim() : '';
        const creating = Object.hasOwn(input, 'spaceName');
        if (creating && Object.hasOwn(input, 'spaceId'))
            throw new Error('Space 名称与 Space ID 只能提供其一');
        if (!root || !isAbsolute(root) || !agentType
            || (creating ? input.spaceName !== undefined && typeof input.spaceName !== 'string' : typeof input.spaceId !== 'string' || !input.spaceId.trim())
            || (input.name !== undefined && typeof input.name !== 'string'))
            throw new Error('请选择 Agent、项目并输入有效的 Space 名称或 ID');
        const value = creating ? input.spaceName?.trim() || basename(resolve(root)) || root : input.spaceId!.trim();
        if (creating && input.domain !== undefined && (typeof input.domain !== 'string' || Array.from(input.domain.trim()).length > 24))
            throw new Error('领域须为字符串，且不能超过 24 个字符');
        const baseUrl = this.config.value.baseUrl, connectionId = connectionIdentity(this.config.value), revision = this.config.revision;
        const known = this.store.memory.all().find(scope => scope.root === resolve(root) && scope.agentType === agentType);
        const binding = known && this.store.binding(known.id);
        if (binding && binding.connectionId !== connectionId && (binding.spaceIds.length || ['creating', 'uncertain'].includes(binding.status)))
            throw new Error('绑定所属云连接不可更改');
        if (binding && ['creating', 'uncertain'].includes(binding.status))
            throw new Error('空间创建结果尚待确认');
        if (binding && binding.spaceIds.length >= 20 && (creating || !binding.spaceIds.includes(value.trim())))
            throw new Error('单个项目绑定空间不能超过20个');
        let spaceId: string | undefined;
        let spaceName = '';
        try {
            if (creating) {
                const context = this.cloudContext(undefined, { agentType, projectName: input.name?.trim() || basename(root), ...(known ? { scopeId: known.id, projectId: known.projectId } : {}) });
                const space = await this.cloud.call<{ space_id: string; space_name?: string }>('create/space', { space_name: value }, context);
                spaceId = space?.space_id?.trim();
                if (!spaceId) throw new Error('创建响应缺少有效的 Space ID，请核对云端结果后再创建');
                if (this.config.revision !== revision) throw new Error('云连接已变更，请重新绑定');
                spaceName = space.space_name || value.trim();
            } else {
                spaceId = value.trim();
            }
            if (contextToken && !await this.projectContext(contextToken))
                throw new Error('当前用户轮已结束或项目身份已变更');
            if (this.config.revision !== revision)
                throw new Error('云连接已变更，请重新绑定');
            const discoveredName = agentType === 'doubao-work' && this.projectCache.get(agentType)?.find(candidate => candidate.root === resolve(root))?.name;
            const target = spaceId;
            const project = this.automatic.bind(known?.id, target, () => this.store.bindProject(
                discoveredName || input.name?.trim() || basename(root) || root, root, target, baseUrl, agentType, spaceName, !!contextToken));
            this.wake();
            if (agentType === 'doubao-work') await this.doubao.configure();
            if (creating) await this.refreshOverview(project.scopeId, spaceId);
            const overview = contextToken && !await this.projectContext(contextToken) ? null : this.cachedOverview(project.scopeId);
            return { ...project, spaceId, spaceName, overview };
        } catch (error) {
            if (creating && spaceId)
                throw Object.assign(new Error(`Space 已创建，但绑定失败：${this.error(error)}`), { spaceId });
            if (creating)
                throw new Error(`Space 创建失败或结果未确认，请核对后再创建：${this.error(error)}`);
            throw error;
        }
    }
    async createContext(input: CreationIdentity) {
        if (this.closed) return { createContext: '', createIdentifiers: '' };
        if (input.agentType === 'doubao-work') return { createContext: '', createIdentifiers: '' };
        if (input.agentType === 'codex-cli') {
            const cwd = typeof input.nativeSessionId === 'string' && await this.codex.sessionDirectory(input.nativeSessionId);
            if (!cwd || this.closed) return { createContext: '', createIdentifiers: '' };
            const startedAt = !this.store.memory.resolve(input.agentType, cwd, false) && ['session-start', 'turn-start'].includes(input.event)
                ? await this.codex.initializationStart(input.nativeSessionId, input.nativeTurnId) : undefined;
            input = { ...input, cwd, ...(startedAt ? { createdAt: startedAt } : {}) };
        }
        if (this.closed) return { createContext: '', createIdentifiers: '' };
        const context = this.store.creation.observe(input);
        await this.initializeNativeSpace(input);
        return context;
    }
    private async initializeNativeSpace(identity: CreationIdentity) {
        if (this.closed) return;
        await this.automaticSpace.ensure(identity);
        this.wake();
    }
    async create(input: { context?: unknown; name?: unknown; domain?: unknown }): Promise<CreateResult> {
        const fail = (status: CreateResult['status'], message: string, spaceId?: string): CreateResult => ({ ok: false, status, data: null, error: { message, ...(spaceId ? { spaceId } : {}) } });
        if (input.name !== undefined && typeof input.name !== 'string'
            || input.domain !== undefined && (typeof input.domain !== 'string' || Array.from(input.domain.trim()).length > 24)
            || Object.keys(input).some(key => !['context', 'name', 'domain'].includes(key)))
            return fail('INVALID_INPUT', '名称和领域须为字符串，领域不能超过 24 个字符；项目由当前会话确定');
        const verified = await this.projectContext(input.context);
        // Read idempotency state after asynchronous host validation, including concurrent requests.
        const context = verified && this.store.creation.get(verified.token);
        if (!context) return fail('CONTEXT_MISSING', '缺少有效的当前会话创建上下文');
        const { root, name } = this.dialogProject(context);
        const spaceName = (input.name as string | undefined)?.trim() || basename(resolve(root)) || root;
        const request = JSON.stringify({ name: spaceName });
        // Earlier receipts also stored domain, which is no longer part of the cloud request.
        if (context.request && JSON.parse(context.request).name !== spaceName) return fail('CONTEXT_MISSING', '当前轮已提交过创建请求，请勿重复创建');
        if (context.result) {
            const result = JSON.parse(context.result) as CreateResult;
            if (!result.data) return result;
            const scope = this.store.memory.get(result.data.scopeId);
            const bound = scope?.connectionId === connectionIdentity(this.config.value) && scope.spaceIds.includes(result.data.spaceId);
            return { ...result, data: { ...result.data, overview: bound ? this.cachedOverview(result.data.scopeId) : null } };
        }
        const running = this.creations.get(context.token);
        if (running) return running;
        if (context.state !== 'ready') return fail('CREATE_UNCERTAIN', '本轮创建请求结果未确认，请核对云端结果；不会自动重试');
        if (connectionError(this.config.value)) return fail('UNAVAILABLE', connectionError(this.config.value)!);
        if (!this.cloud.freeRequests) return fail('UNAVAILABLE', '云服务请求繁忙，请稍后再试');
        this.store.db.prepare("UPDATE create_contexts SET state='creating',request=? WHERE token=? AND state='ready'").run(request, context.token);
        const work = (async (): Promise<CreateResult> => {
            let result: CreateResult;
            try {
                const project = await this.bindProject({ root, name, agentType: context.agentType, spaceName }, context.token);
                result = { ok: true, status: 'CREATED', data: { spaceId: project.spaceId, spaceName: project.spaceName, root: project.root,
                    agentType: context.agentType, projectId: project.id, scopeId: project.scopeId, uploadStartsNextTurn: true, overview: project.overview }, error: null };
                if (project.overview !== null) this.store.markHostContextDelivered(context.agentType, context.nativeSessionId);
            } catch (error) {
                const spaceId = error instanceof Error && 'spaceId' in error && typeof error.spaceId === 'string' ? error.spaceId : undefined;
                result = fail(spaceId ? 'BINDING_FAILED' : 'CREATE_UNCERTAIN', this.error(error), spaceId);
            }
            // Replays read the overview from the current bindings.
            const receipt = result.data ? { ...result, data: { ...result.data, overview: null } } : result;
            this.store.db.prepare('UPDATE create_contexts SET state=?,result=? WHERE token=?').run(result.status, JSON.stringify(receipt), context.token);
            return result;
        })();
        this.creations.set(context.token, work);
        try { return await work; } finally { this.creations.delete(context.token); }
    }
    async bindContext(input: { agentType?: unknown; nativeSessionId?: unknown; answerId?: unknown }) {
        if (typeof input.agentType !== 'string' || !input.agentType.trim()
            || typeof input.nativeSessionId !== 'string' || !input.nativeSessionId.trim()
            || Object.keys(input).some(key => !['agentType', 'nativeSessionId', 'answerId'].includes(key))) return { context: '' };
        if (input.agentType === 'doubao-work')
            return { context: await this.doubao.bindContext(input.nativeSessionId, input.answerId) };
        if ('answerId' in input) return { context: '' };
        const current = this.store.row('SELECT token FROM create_contexts WHERE agentType=? AND nativeSessionId=? AND current=1', input.agentType, input.nativeSessionId);
        return { context: current ? String(current.token) : '' };
    }
    async projectContext(token: unknown) {
        if (typeof token !== 'string') return;
        const identity = this.store.creation.get(token);
        if (identity && !this.store.memory.configured(identity.agentType)) return;
        if (identity?.agentType !== 'doubao-work') return identity;
        if (await this.doubao.verifies(identity)) return this.store.creation.get(token);
    }
    private dialogProject(context: CreationContext) {
        const project = this.store.row('SELECT p.root,p.name FROM sessions s JOIN tasks t ON t.id=s.taskId JOIN projects p ON p.id=t.projectId WHERE s.agentType=? AND s.nativeSessionId=?', context.agentType, context.nativeSessionId)
            ?? this.store.projectForDirectory(context.cwd, context.agentType);
        const root = String(project?.root ?? context.cwd);
        return { root, name: String(project?.name ?? basename(root)) };
    }
    async bindDialog(input: { context?: unknown; spaceId?: unknown }): Promise<BindResult> {
        const fail = (status: BindResult['status'], message: string): BindResult => ({ ok: false, status, data: null, error: { message } });
        if (typeof input.spaceId !== 'string' || !input.spaceId.trim()
            || Object.keys(input).some(key => !['context', 'spaceId'].includes(key)))
            return fail('INVALID_INPUT', '请提供 Space ID；项目和 Agent 由当前会话确定');
        const context = await this.projectContext(input.context);
        if (!context) return fail('CONTEXT_MISSING', '缺少有效的当前会话绑定身份');
        const spaceId = input.spaceId.trim();
        const { root, name } = this.dialogProject(context);
        const scope = this.store.memory.all().find(item => item.root === resolve(root) && item.agentType === context.agentType);
        const binding = scope && this.store.binding(scope.id);
        if (binding && binding.connectionId !== connectionIdentity(this.config.value) && (binding.spaceIds.length || ['creating', 'uncertain'].includes(binding.status)))
            return fail('UNAVAILABLE', '绑定所属云连接不可更改');
        if (scope && binding?.spaceIds.includes(spaceId)) {
            const space = this.store.spaces(scope.id).find(item => item.spaceId === spaceId);
            const overview = this.cachedOverview(scope.id);
            if (overview !== null) this.store.markHostContextDelivered(context.agentType, context.nativeSessionId);
            return { ok: true, status: 'ALREADY_BOUND', data: { spaceId, spaceName: space?.name ?? '', root,
                agentType: context.agentType, projectId: scope.projectId, scopeId: scope.id, uploadStartsNextTurn: true, overview }, error: null };
        }
        try {
            const project = await this.bindProject({ root, name, agentType: context.agentType, spaceId }, context.token);
            if (project.overview !== null) this.store.markHostContextDelivered(context.agentType, context.nativeSessionId);
            return { ok: true, status: 'BOUND', data: { spaceId: project.spaceId, spaceName: project.spaceName, root: project.root,
                agentType: context.agentType, projectId: project.id, scopeId: project.scopeId, uploadStartsNextTurn: true, overview: project.overview }, error: null };
        } catch (error) {
            return fail('UNAVAILABLE', this.error(error));
        }
    }
    async listSpaces(input: Record<string, unknown>, hostContext?: unknown) {
        if (Object.keys(input).some(key => key !== 'scope') || !['account', 'project'].includes(String(input.scope)))
            return { ok: false, status: 'INVALID_INPUT', data: null, error: { message: 'scope 必须为 account 或 project' } };
        if (input.scope === 'account') {
            const result = await personalMemory(this, { command: 'space list', input: {} });
            return { ...result, scope: 'account' };
        }
        const result = await this.projectSpacesDialog({ context: hostContext });
        return { ...result, scope: 'project', data: result.data ? { root: result.data.root, spaces: result.data.spaces } : null };
    }
    async projectSpacesDialog(input: { context?: unknown }): Promise<SpacesResult> {
        const fail = (status: SpacesResult['status'], message: string): SpacesResult => ({ ok: false, status, data: null, error: { message } });
        if (Object.keys(input).some(key => key !== 'context'))
            return fail('INVALID_INPUT', '查询无需参数；项目和 Agent 由当前会话确定');
        const context = await this.projectContext(input.context);
        if (!context) return fail('CONTEXT_MISSING', '缺少有效的当前会话身份');
        const { agentType, root, spaces } = this.localProjectSpaces(context);
        return { ok: true, status: spaces.length ? 'FOUND' : 'EMPTY', data: { agentType, root, spaces }, error: null };
    }
    private localProjectSpaces(context: CreationContext) {
        const project = this.dialogProject(context);
        let root = resolve(project.root);
        if (!this.store.row('SELECT id FROM projects WHERE root=?', root)) {
            try { root = realpathSync(root); } catch { /* Keep the host's absolute path when the directory is unavailable. */ }
            root = String(this.store.projectForDirectory(root, context.agentType)?.root ?? root);
        }
        const bindings = this.store.rows(`SELECT a.id AS scopeId,b.spaceId,b.name,b.status FROM bindings b
            JOIN project_agents a ON a.id=b.objectId JOIN projects p ON p.id=a.projectId
            WHERE p.root=? AND b.spaceId IS NOT NULL ORDER BY b.rowid`, root);
        const unique = new Map<string, { spaceId: string; name: string }>();
        for (const binding of bindings) {
            const spaceId = String(binding.spaceId), name = String(binding.name);
            if (!unique.has(spaceId) || !unique.get(spaceId)!.name && name) unique.set(spaceId, { spaceId, name });
        }
        return { agentType: context.agentType, root, bindings, spaces: [...unique.values()] };
    }
    async unbindDialog(input: { context?: unknown; spaceId?: unknown }): Promise<UnbindResult> {
        const fail = (status: UnbindResult['status'], message: string): UnbindResult => ({ ok: false, status, data: null, error: { message } });
        if (typeof input.spaceId !== 'string' || !input.spaceId.trim()
            || Object.keys(input).some(key => !['context', 'spaceId'].includes(key)))
            return fail('INVALID_INPUT', '请提供 Space ID；项目和 Agent 由当前会话确定');
        try {
            const context = await this.projectContext(input.context);
            if (!context) return fail('CONTEXT_MISSING', '缺少有效的当前会话解绑身份');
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
        if (!this.store.memory.get(objectId)) throw new Error('绑定对象不存在');
        return this.store.spaces(objectId);
    }
    async event(event: AgentEvent): Promise<EventResult> {
        if (this.closed || event.agentType === 'doubao-work') return { sessionId: '', conversationId: null, context: '', overview: '', identifiers: '' };
        if (!await this.activation(event)) return { sessionId: '', conversationId: null, context: '', overview: '', identifiers: '' };
        if (event.event === 'session-start') return this.sessionStarted(event);
        this.store.requireCaptureSpace();
        if (event.agentType === 'copilot-cli' && ['agentStop', 'sessionEnd'].includes(String(object(event.raw).hook_event_name))) this.copilot.enqueue(event);
        if (event.agentType === 'prime-agent' && object(event.raw).primeNative === true || event.agentType === 'cursor-cli' || event.agentType === 'codex-cli' || event.agentType === 'claude-code' && object(event.raw).hook_event_name) {
            const context = await (event.agentType === 'prime-agent' ? this.prime : event.agentType === 'cursor-cli' ? this.cursor : event.agentType === 'claude-code' ? this.claude : this.codex).context(event);
            if (!context) return { sessionId: '', conversationId: null, context: '', overview: '', identifiers: '' };
            this.store.setSessionTitle(context.sessionId, event.title, event.titleRevision);
            const session = this.store.session(context.sessionId)!;
            const overview = await this.overview(session), ids = identifiers(context.sessionId, context.conversationId);
            if (!this.store.memory.forSession(session)) return { sessionId: '', conversationId: null, context: '', overview: '', identifiers: '' };
            return { ...context, overview, identifiers: ids, overviewDelivered: !!session.overviewDelivered || this.store.hostContextDelivered(session.agentType, session.nativeSessionId), context: [overview, ids].filter(Boolean).join('\n\n') };
        }
        if (!event.agentType || !event.nativeSessionId || !event.cwd) throw new Error('缺少可靠会话身份或工作目录');
        if (event.agentType === 'qwenwork-cn') {
            event.records = qwenworkRecords(this.store, event);
            if (event.event === 'turn-end' && event.nativeTurnId) this.store.creation.observe({ ...event, createdAt: isoTime(object(event.raw).createdAt) });
        }
        const turnKey = event.nativeTurnId ?? event.turnKey;
        if (event.event === 'turn-start' && !turnKey?.trim()) throw new Error('需要可靠的用户轮边界');
        const known = this.store.row('SELECT id FROM sessions WHERE agentType=? AND nativeSessionId=?', event.agentType, event.nativeSessionId);
        const parent = event.parentNativeSessionId && this.store.row('SELECT id FROM sessions WHERE agentType=? AND nativeSessionId=?', event.agentType, event.parentNativeSessionId);
        const scope = known ? this.store.memory.forSession(this.store.session(String(known.id))!)
            : parent ? this.store.memory.forSession(this.store.session(String(parent.id))!) : this.store.memory.resolve(event.agentType, event.cwd);
        if (!scope) return { sessionId: '', conversationId: null, context: '', overview: '', identifiers: '' };
        const records = event.records && this.store.admittedTraces(event.agentType, scope.id, event.records);
        // Lifecycle and naming notifications do not establish a task. A submitted
        // input may reserve its context before the transcript body is flushed.
        if (!known
            && event.event !== 'turn-start'
            && !records?.length)
            return { sessionId: '', conversationId: null, context: '', overview: '', identifiers: '' };
        const session = this.store.registerSession(event);
        if (event.event === 'turn-start')
            this.store.startTurn(session.id, turnKey!);
        if (records?.length)
            this.store.capture(session.id, records.map(record => ({ ...record, nativeTurnId: record.nativeTurnId ?? turnKey })));
        if (event.event === 'turn-end' || event.event === 'session-end') {
            const keys = new Set(records?.map(record => record.nativeTurnId).filter((key): key is string => !!key));
            if (turnKey) keys.add(turnKey);
            if (event.event === 'session-end') for (const turn of this.store.rows('SELECT nativeKey FROM turns WHERE sessionId=? AND completedAt IS NULL', session.id)) keys.add(String(turn.nativeKey));
            for (const key of keys) this.store.finalizeTurn(session.id, key, key === turnKey ? this.store.memory.recordTime(event.raw) : undefined);
            if (!turnKey || event.event === 'session-end') this.store.finalizeTurn(session.id, undefined, this.store.memory.recordTime(event.raw));
        }
        const current = this.store.session(session.id)!;
        const overview = await this.overview(current);
        if (this.store.memory.forSession(current)?.enabledAt !== scope.enabledAt) return { sessionId: '', conversationId: null, context: '', overview: '', identifiers: '' };
        const ids = identifiers(current.id, current.currentTurnId);
        return { sessionId: current.id, conversationId: current.currentTurnId, overview, overviewDelivered: !!current.overviewDelivered || this.store.hostContextDelivered(current.agentType, current.nativeSessionId), identifiers: ids, context: [overview, ids].filter(Boolean).join('\n\n') };
    }
    overview(session: Session): string {
        return this.store.memory.forSession(session) ? this.cachedOverview(session.objectId) ?? '' : '';
    }
    private cachedOverview(scopeId: string): string | null {
        if (this.closed) return null;
        const content = this.store.projectOverviewContent(scopeId);
        return content === null ? null : overviewText(content);
    }
    private async refreshOverview(scopeId: string, spaceId: string): Promise<void> {
        if (this.closed) return;
        const scope = this.store.memory.get(scopeId);
        if (!scope || !this.store.matchesConnection(scope.connectionId)) return;
        const binding = this.store.row('SELECT boundAt FROM bindings WHERE objectId=? AND connectionId=? AND spaceId=?', scopeId, scope.connectionId, spaceId);
        if (!binding) return;
        this.store.ensureProjectOverview(scopeId, spaceId);
        const key = JSON.stringify([scopeId, scope.connectionId, spaceId, binding.boundAt]);
        const running = this.overviewLoads.get(key);
        if (running) return running;
        // Keep at most one fully bound project's worth of refresh work in memory.
        // Extra scopes keep their stale timestamp and can retry on the next session opening.
        if (this.overviewLoads.size >= 20) return;
        const revision = this.config.revision;
        const work = (async () => {
            try {
                if (this.cloud.freeRequests <= 1) {
                    // Leave one cloud slot for an interactive request while warming the cache.
                    while (!this.closed && this.cloud.freeRequests <= 1) await this.cloud.nextRelease();
                    if (this.closed || this.config.revision !== revision) return;
                    const current = this.store.row('SELECT boundAt FROM bindings WHERE objectId=? AND connectionId=? AND spaceId=?', scopeId, scope.connectionId, spaceId);
                    if (current?.boundAt !== binding.boundAt) return;
                }
                const data = await this.cloud.call<{ topic_detail_list: Record<string, unknown>[] }>('get/memory', { space_id: spaceId, page: 1, size: 10 }, this.cloudContext(undefined, { scopeId, spaceId }));
                if (this.closed || this.config.revision !== revision) return;
                if (!Array.isArray(data.topic_detail_list)) throw new Error('云端概览缺少主题列表');
                this.store.saveProjectOverview(scopeId, scope.connectionId, spaceId, String(binding.boundAt), topicContent(data.topic_detail_list));
            } catch (error) {
                if (!this.closed) this.store.diagnostic(this.error(error));
            }
        })();
        this.overviewLoads.set(key, work);
        try { await work; }
        finally { if (this.overviewLoads.get(key) === work) this.overviewLoads.delete(key); }
    }
    private async sessionStarted(event: AgentEvent): Promise<EventResult> {
        const empty: EventResult = { sessionId: '', conversationId: null, context: '', overview: '', identifiers: '' };
        const known = this.store.row('SELECT id,cwd,objectId,overviewDelivered FROM sessions WHERE agentType=? AND nativeSessionId=?', event.agentType, event.nativeSessionId);
        const parent = event.parentNativeSessionId && this.store.row('SELECT objectId FROM sessions WHERE agentType=? AND nativeSessionId=?', event.agentType, event.parentNativeSessionId);
        const cwd = known ? String(known.cwd) : event.agentType === 'codex-cli' ? await this.codex.sessionDirectory(event.nativeSessionId) : event.cwd;
        const scope = known ? this.store.memory.forSession(this.store.session(String(known.id))!)
            : parent ? this.store.memory.get(String(parent.objectId)) : cwd ? this.store.memory.resolve(event.agentType, cwd) : undefined;
        if (!scope?.spaceIds.length || !this.store.matchesConnection(scope.connectionId)) return empty;
        const profile = profiles.find(item => item.agentId === event.agentType);
        if (profile && cwd) this.store.creation.observe({ agentType: event.agentType, nativeSessionId: event.nativeSessionId, cwd, event: 'session-start', parentNativeSessionId: event.parentNativeSessionId });
        this.store.db.prepare('UPDATE create_hosts SET overviewDelivered=0 WHERE agentType=? AND nativeSessionId=?').run(event.agentType, event.nativeSessionId);
        this.store.db.prepare('UPDATE sessions SET overviewDelivered=0 WHERE agentType=? AND nativeSessionId=?').run(event.agentType, event.nativeSessionId);
        const previous = this.cachedOverview(scope.id) ?? '';
        const refresh = Promise.all(scope.spaceIds.filter(spaceId => {
            this.store.ensureProjectOverview(scope.id, spaceId);
            const fetchedAt = this.store.projectOverview(scope.id, spaceId)?.fetchedAt;
            return !fetchedAt || !Number.isFinite(Date.parse(fetchedAt)) || Date.now() - Date.parse(fetchedAt) > 6 * 60 * 60 * 1000;
        }).map(spaceId => this.refreshOverview(scope.id, spaceId)));
        let overview = previous;
        if (profile?.sessionStartBlocking) { await refresh; overview = this.cachedOverview(scope.id) ?? ''; }
        else void refresh.catch(error => { if (!this.closed) this.store.diagnostic(this.error(error)); });
        if (this.closed || !this.store.matchesConnection(scope.connectionId) || this.store.memory.get(scope.id)?.enabledAt !== scope.enabledAt) return empty;
        return { ...empty, sessionId: known ? String(known.id) : '', overview, context: overview, overviewDelivered: false };
    }
    async bind(objectId: string, spaceId: string) {
        const scope = this.store.memory.get(objectId);
        if (!scope) throw new Error('请选择 Agent 与项目绑定关系');
        spaceId = spaceId.trim();
        const result = this.automatic.bind(objectId, spaceId, () => this.store.bind(objectId, spaceId, this.config.value.baseUrl));
        this.wake();
        if (scope.agentType === 'doubao-work') await this.doubao.configure();
        return { ...result, overview: this.cachedOverview(objectId) };
    }
    unbind(scopeId: string, spaceId: string) {
        const result = this.store.unbind(scopeId, spaceId);
        this.automatic.bindingChanged();
        this.wake();
        if (this.store.memory.get(scopeId)?.agentType === 'doubao-work') void this.doubao.configure();
        return result;
    }
    add(input: Record<string, unknown>) { return addMemory(this, input); }
    private async searchTurn(input: { context?: string; sessionId?: string; conversationId?: string }) {
        if (input.context !== undefined) {
            if (input.sessionId !== undefined || input.conversationId !== undefined) return;
            const identity = await this.projectContext(input.context);
            return identity && this.store.creation.memoryTurn(identity);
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
    }): Promise<SearchResult> {
        const fail = (status: SearchStatus, message: string): SearchResult => ({ ok: false, status, data: null, error: { message } });
        const { query } = input;
        if (typeof query !== 'string' || !query.trim())
            return fail('INVALID_QUERY', '查询内容不能为空');
        if (input.context !== undefined && input.sessionId === undefined && input.conversationId === undefined) {
            const identity = await this.projectContext(input.context);
            if (!identity) return fail('CONTEXT_MISSING', '当前宿主身份已失效');
            if (!contextScope(this, identity)?.spaceIds.length) {
                const result = await personalMemory(this, { command: 'search', input: { ...input.options, query }, context: input.context });
                if (!result.ok) return fail(result.status === 'CONTEXT_MISSING' ? 'CONTEXT_MISSING' : 'UNAVAILABLE', result.error?.message ?? '个人记忆暂不可用');
                const content = String(object(result.data).content ?? '');
                return { ok: true, status: content ? 'FOUND' : 'EMPTY', data: { content }, error: null };
            }
        }
        if (input.options && Object.keys(input.options).length)
            return fail('INVALID_QUERY', '项目检索扩展参数尚未接入');
        const turn = await this.searchTurn(input);
        if (!turn || !this.store.validContext(turn.sessionId, turn.conversationId))
            return fail('CONTEXT_MISSING', '当前会话或轮次标识无效');
        const session = this.store.session(turn.sessionId)!;
        const scope = this.store.memory.forSession(session);
        if (!scope) return fail('UNAVAILABLE', '当前 Agent 与项目未启用记忆');
        const binding = this.store.binding(session.objectId);
        const revision = this.config.revision;
        try {
            if (!binding?.spaceIds.length || binding.connectionId !== connectionIdentity(this.config.value))
                throw new Error('无可用空间关联或连接已变更');
            const { content } = await this.cloud.call<{ content: string }>('search/memory', { user_id: this.config.value.userId, query, space_ids: binding.spaceIds, include_memory_view: ['detail_factual', 'preference', 'tool_memory', 'skill', 'profile', 'event', 'project'] }, this.cloudContext(session, { conversationId: turn.conversationId }));
            if (input.context !== undefined && !await this.projectContext(input.context)) return fail('CONTEXT_MISSING', '当前用户轮已变更');
            if (this.config.revision !== revision) return fail('UNAVAILABLE', '检索期间云连接配置已变更');
            const current = this.store.binding(session.objectId);
            if (this.store.memory.forSession(session)?.enabledAt !== scope.enabledAt) return fail('UNAVAILABLE', '当前 Agent 与项目绑定已变更');
            if (current?.connectionId !== binding.connectionId || JSON.stringify(current.spaceIds) !== JSON.stringify(binding.spaceIds))
                throw new Error('检索期间空间关联已变更');
            this.store.recall(session.id, turn.conversationId, 'search', query, content, 'returned');
            return { ok: true, status: content ? 'FOUND' : 'EMPTY', data: { content }, error: null };
        }
        catch (error) {
            if (this.store.memory.forSession(session)?.enabledAt !== scope.enabledAt) return fail('UNAVAILABLE', '当前 Agent 与项目未启用记忆');
            this.store.diagnostic(this.error(error));
            this.store.recall(session.id, turn.conversationId, 'search', query, '', 'failed');
            return fail('UNAVAILABLE', '项目记忆暂不可用');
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
    private pruneTraces() {
        return this.pruning ??= this.pruneTraceBatches().finally(() => { this.pruning = undefined; });
    }
    private async pruneTraceBatches() {
        while (!this.closed && this.store.expireLiveTraces(this.deliveries)) await yieldToIO();
    }
    private async runSync() {
        await this.pruneTraces();
        await this.capture();
        // Explicit sync remains useful for CLI/tests, but cannot drain forever.
        for (let pass = 0; pass < 20 && !this.closed; pass++) {
            await this.upload();
            if (this.closed) return;
            if (!this.preparing && !this.historyReady()) break;
            await this.prepareHistory();
        }
    }
    private historyReady() {
        return !this.closed && !this.preparing && !this.config.value.paused && !connectionError(this.config.value)
            && (!!this.automatic.next(this.sendingTo) || [...this.historyUploads].some(([id, job]) => !job.error
                && this.store.memory.get(id)?.connectionId === connectionIdentity(this.config.value)
                && this.deliveries.canQueue(1,job.waitingBytes) && !this.deliveries.historyRunning(id)));
    }
    private prepareHistory(): Promise<void> {
        if (this.preparing) return this.preparing;
        const job = this.automatic.next(this.sendingTo);
        const step = job ? this.automatic.advance(job) : this.advanceHistory();
        this.preparing = step.finally(() => { this.preparing = null; });
        return this.preparing;
    }
    private async advanceHistory() {
        for (const [scopeId, job] of this.historyUploads) {
            if (this.closed) return;
            const scope = this.store.memory.get(scopeId);
            if (!scope?.spaceIds.length) { await job.steps.return(undefined); this.historyUploads.delete(scopeId); continue; }
            if (scope.connectionId !== connectionIdentity(this.config.value) || job.error) continue;
            const failure = job.batchId ? this.deliveries.historyError(scopeId, job.batchId) : undefined;
            if (failure) { job.error = failure; await job.steps.return(undefined); continue; }
            if (!this.deliveries.canQueue(1,job.waitingBytes) || this.deliveries.historyRunning(scopeId)) continue;
            try {
                const next = await job.steps.next();
                if (next.done) this.historyUploads.delete(scopeId);
                else if (typeof next.value === 'number') job.waitingBytes = next.value;
                else { job.batchId = next.value; job.waitingBytes = undefined; }
            } catch (error) { job.error = this.error(error); }
        }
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
        if (this.config.value.paused || connectionError(this.config.value)) return;
        this.liveQueued = true;
        for (let sent = 0; sent < 20; sent++) {
            if (this.closed || this.config.value.paused || connectionError(this.config.value)) return;
            if (this.liveQueued) {
                this.liveQueued = false;
                this.deliveries.queueLive();
            }
            const queued = this.deliveries.nextPending();
            if (!queued) return;
            if (!this.cloud.freeRequests) {
                await this.cloud.nextRelease();
                continue;
            }
            const delivery = this.deliveries.ready(queued);
            if (!delivery) continue;
            const scope = this.store.memory.get(String(delivery.objectId));
            if (!scope?.spaceIds.includes(String(delivery.spaceId)) || scope.connectionId !== delivery.connectionId || scope.connectionId !== connectionIdentity(this.config.value)) continue;
            const attempts = Number(delivery.attempts) + 1;
            const userId = delivery.userId ?? this.config.value.userId;
            this.deliveries.update(delivery, { status: 'sending', attempts, userId });
            this.sendingTo = {scopeId:scope.id,spaceId:String(delivery.spaceId)};
            try {
                const data = await this.cloud.call<{ success: boolean; task_id?: string; status?: string }>('add/message', {
                    ...this.deliveries.request(String(delivery.sessionId), String(delivery.spaceId), JSON.parse(String(delivery.messages))), user_id: userId,
                }, this.deliveryContext(delivery));
                if (data.success !== true || typeof data.task_id !== 'string' || !data.task_id.trim()) throw Object.assign(new Error('上传缺少接收确认或task_id'), { uncertain: true });
                this.deliveries.update(delivery, { status: 'accepted', taskId: data.task_id, processingStatus: null, nextRunAt: 0, error: null });
            } catch (error) {
                const failure = error as { uncertain?: boolean; retryAfterMs?: number; httpStatus?: number; businessCode?: string | number };
                if (!this.deliveries.isPending(delivery)) {
                    if (failure.uncertain === false) this.deliveries.recordLateRejection(delivery);
                    continue;
                }
                if (failure.uncertain === false && String(failure.businessCode) === '40305'
                    && this.deliveries.splitRejected(delivery, failure.retryAfterMs)) continue;
                const delay = retryDelay(attempts, failure.retryAfterMs);
                this.deliveries.update(delivery, { status: failure.uncertain ? 'blocked' : 'pending', nextRunAt: Date.now() + delay, error: this.error(error) });
            } finally { this.sendingTo = undefined; }
        }
    }

    error(error: unknown) { const message = error instanceof Error ? error.message : String(error); return this.config.value.apiKey ? message.replaceAll(this.config.value.apiKey, '[REDACTED]') : message; }
}
