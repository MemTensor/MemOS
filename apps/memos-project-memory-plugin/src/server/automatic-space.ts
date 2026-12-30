import { sidebarKey, supportsSidebarProject } from '../adapters/_shared/sidebar-project.ts';
import { directoryKey } from '../storage/directory-bindings.ts';
import type { CodexProject } from '../adapters/codex-cli/projects.ts';
import type { SpaceAccess } from './space-access.ts';
import { basename, isAbsolute, resolve } from 'node:path';
import { adapterInstalled } from '../adapters/installer.ts';
import { profiles } from '../adapters/registry.ts';
import { isoTime } from '../adapters/_shared/transcript.ts';
import type { CloudClient } from '../cloud/client.ts';
import { connectionError, connectionIdentity } from '../config/config.ts';
import type { CreationIdentity } from '../storage/create-contexts.ts';
import type { Store } from '../storage/store.ts';
import { throwIfExpired, type RequestBudget } from '../adapters/_shared/deadline.ts';
import type { AutomaticHistory } from './automatic-history.ts';

type Pending = { start: string; work: Promise<void>; scopeId?: string };

/** A project owns its initialization, even when several native sessions arrive together. */
export class AutomaticSpace {
    private store: Store;
    private cloud: CloudClient;
    private history: AutomaticHistory;
    private home?: string;
    private access: SpaceAccess;
    private closed = false;
    private running = new Map<string, Pending>();
    private manual = new Set<string>();

    isManualCreation(root: string) {
        return this.manual.has(directoryKey(root) ?? root);
    }

    startManualCreation(root: string) {
        const key = directoryKey(root) ?? root;
        this.manual.add(key);
        return () => this.manual.delete(key);
    }

    constructor(store: Store, cloud: CloudClient, history: AutomaticHistory, access: SpaceAccess, home?: string) {
        this.store = store; this.cloud = cloud; this.history = history; this.access = access; this.home = home;
        // This service owns the creation jobs. A prior process cannot still deliver its receipt.
        // Keep any saved ID so the next session can finish binding without another cloud create.
        store.db.exec("UPDATE bindings SET status='unbound' WHERE spaceId IS NULL AND status IN ('creating','uncertain')");
    }

    close() { this.closed = true; return [...this.running.values()].map(job => job.work); }

    async ensure(identity: CreationIdentity, budget: RequestBudget = {}): Promise<void> {
        throwIfExpired(budget.deadlineAt);
        const config = this.store.config!;
        if (this.closed || connectionError(config.value)
            || !['session-start', 'turn-start'].includes(identity.event) || !isAbsolute(identity.cwd)) return;
        const profile = profiles.find(item => item.agentId === identity.agentType);
        if (!profile || !await adapterInstalled(profile, { home: this.home }) || this.closed) return;
        if (connectionError(config.value)) return;
        const host = this.store.row('SELECT cwd FROM create_hosts WHERE agentType=? AND nativeSessionId=?', identity.agentType, identity.nativeSessionId);
        const native = this.store.projectIdentity(identity.agentType, identity.nativeSessionId, identity.parentNativeSessionId);
        if (native === null) return;
        const root = native?.root ?? resolve(String(host?.cwd ?? identity.cwd));
        const projectKey = directoryKey(root, native && sidebarKey(identity.agentType, native.id));
        if (!projectKey) return;
        if (this.isManualCreation(projectKey) ||
            this.store.revokedSession(identity.agentType, identity.nativeSessionId)) return;
        const project = native ?? this.store.projectForDirectory(root);
        const connection = connectionIdentity(config.value), key = JSON.stringify([projectKey, connection]);
        const start = isoTime(identity.createdAt) ?? new Date().toISOString();
        const pending = this.running.get(key);
        if (pending) {
            if (start < pending.start) pending.start = start;
            const owner = pending.scopeId && this.store.memory.get(pending.scopeId);
            if (pending.scopeId && owner && owner.agentType === identity.agentType
                && (!native || owner.projectId === sidebarKey(identity.agentType, native.id))) {
                this.claimAttempt(pending.scopeId, connection, identity.nativeSessionId);
                if (identity.event === 'turn-start') this.store.db.prepare(`UPDATE bindings SET triggerTurn=?
                    WHERE objectId=? AND spaceId IS NULL AND connectionId=? AND triggerSession=? AND triggerTurn IS NULL`)
                    .run(identity.nativeTurnId ?? identity.turnKey ?? null,pending.scopeId,connection,identity.nativeSessionId);
            }
            await pending.work;
            // The winning adapter may have registered a different native project.
            if (!this.closed && connectionIdentity(config.value) === connection
                && !this.store.revokedSession(identity.agentType, identity.nativeSessionId)
                && (!supportsSidebarProject(identity.agentType) || this.sameProject(identity, native))) {
                this.join(identity, root, native, start);
            }
            return;
        }
        const job: Pending = { start, work: Promise.resolve() };
        job.work = this.initialize(identity, root, String(project?.name ?? (basename(root) || root)), connection, job, budget, native)
            .catch(error => { if (!this.closed) this.store.diagnostic(error instanceof Error ? error.message : String(error)); })
            .finally(() => { this.running.delete(key); });
        this.running.set(key, job);
        return job.work;
    }

    private sameProject(identity: CreationIdentity, original: CodexProject | undefined) {
        const current = this.store.projectIdentity(identity.agentType, identity.nativeSessionId, identity.parentNativeSessionId);
        return original ? current?.id === original.id && current.root === original.root : current === undefined;
    }

    private join(identity: CreationIdentity, root: string, native: CodexProject | undefined, start: string) {
        const store = this.store;
        const project = native ? store.ensureSidebarProject(native, identity.agentType) : store.projectForDirectory(root) ?? store.createProject(basename(root) || root, root);
        const id = store.memory.ensure(project.id, identity.agentType);
        store.directoryBindings.inherit(id, { start, session: identity.nativeSessionId, turn: identity.nativeTurnId ?? identity.turnKey });
    }

    // Session-start and turn-start can both fire, including after a service restart.
    private claimAttempt(scopeId: string, connection: string, sessionId: string) {
        return this.store.db.prepare('INSERT OR IGNORE INTO auto_space_attempts(scopeId,connectionId,nativeSessionId) VALUES(?,?,?)')
            .run(scopeId, connection, sessionId).changes > 0;
    }

    private async initialize(identity: CreationIdentity, root: string, name: string, connection: string, job: Pending, budget: RequestBudget, native?: CodexProject) {
        const { agentType, nativeSessionId } = identity;
        const store = this.store, config = store.config!;
        let scopeId: string, spaceId: string | undefined;
        store.db.exec('BEGIN IMMEDIATE');
        try {
            const project = native ? store.ensureSidebarProject(native, identity.agentType) : store.projectForDirectory(root) ?? store.createProject(name, root);
            scopeId = store.memory.ensure(project.id, agentType);
            // A pending cloud receipt must be resolved on its original scope.
            if (!store.binding(scopeId)?.spaceIds.length && store.directoryBindings.peers(scopeId).some(id => store.row(
                'SELECT 1 FROM bindings WHERE objectId=? AND spaceId IS NULL AND pendingSpaceId IS NOT NULL', id))) {
                store.db.exec('COMMIT'); return;
            }
            if (store.directoryBindings.inherit(scopeId, { start: job.start, session: nativeSessionId,
                turn: identity.nativeTurnId ?? identity.turnKey }) === 'conflict') {
                store.db.exec('COMMIT');
                store.diagnostic('Existing Space bindings differ for this directory. Choose which Spaces to keep before joining.');
                return;
            }
            const binding = store.binding(scopeId);
            if (binding?.spaceIds.length) {
                if (!native && store.row('SELECT 1 FROM sessions WHERE agentType=? AND cwd=? AND parentNativeSessionId IS NULL AND objectId<>? LIMIT 1', agentType, root, scopeId))
                    store.bindProject(name, root, binding.spaceIds[0]!, config.value.baseUrl, agentType);
                store.db.exec('COMMIT'); return;
            }
            const prior = store.row('SELECT pendingSpaceId FROM bindings WHERE objectId=? AND spaceId IS NULL', scopeId);
            spaceId = prior?.pendingSpaceId ? String(prior.pendingSpaceId) : undefined;
            if (spaceId && binding?.connectionId !== connection) throw new Error('自动初始化的云连接已变更，请核对原创建结果');
            if (binding?.status === 'creating' || (!spaceId && !this.claimAttempt(scopeId, connection, nativeSessionId))) {
                store.db.exec('COMMIT'); return;
            }
            if (!spaceId) job.scopeId = scopeId;
            store.setCreating(scopeId, config.value.baseUrl);
            if (!spaceId) store.db.prepare(`UPDATE bindings SET triggerSession=?,triggerTurn=?,triggerAt=?
                WHERE objectId=? AND spaceId IS NULL`).run(nativeSessionId,identity.nativeTurnId ?? identity.turnKey ?? null,job.start,scopeId);
            store.db.exec('COMMIT');
        } catch (error) { store.db.exec('ROLLBACK'); throw error; }

        try {
            if (spaceId) {
                // Recovery is part of session startup. An old receipt cannot authorize a new binding.
                await this.access.require(spaceId);
            } else {
                const receipt = await this.cloud.call<{ space_id: string; space_name?: string }>('create/space',
                    { space_name: native ? name : basename(root) || root }, { agentType, scopeId, projectName: name }, budget);
                if (typeof receipt.space_id !== 'string' || !receipt.space_id.trim())
                    throw new Error('自动创建响应缺少 Space ID，请核对云端结果');
                spaceId = receipt.space_id.trim();
                if (this.closed || connectionIdentity(config.value) !== connection) return;
                this.access.created(spaceId, typeof receipt.space_name === 'string' && receipt.space_name.trim() || name);
                store.db.prepare('UPDATE bindings SET pendingSpaceId=?,name=? WHERE objectId=? AND spaceId IS NULL AND connectionId=?')
                    .run(spaceId, (typeof receipt.space_name === 'string' && receipt.space_name.trim()) || name, scopeId, connection);
            }
            if (this.closed || connectionIdentity(config.value) !== connection) return;
            const profile = profiles.find(item => item.agentId === agentType)!;
            if (!await adapterInstalled(profile, { home: this.home }) || this.closed
                || connectionIdentity(config.value) !== connection) return;
            const target = spaceId;
            if (supportsSidebarProject(agentType) && !this.sameProject(identity, native)) return;
            const replacement = store.revokedProject(agentType, root, nativeSessionId);
            this.history.bind(scopeId, target, () => {
                const claim = store.row('SELECT name,pendingSpaceId,triggerSession,triggerTurn,triggerAt FROM bindings WHERE objectId=? AND spaceId IS NULL AND connectionId=?', scopeId, connection);
                if (claim?.pendingSpaceId !== target) throw new Error('自动创建的绑定状态已变更');
                store.db.prepare('DELETE FROM bindings WHERE objectId=? AND spaceId IS NULL').run(scopeId);
                // Keep the exact trigger as well as the normal live upload boundary.
                const from = String(claim.triggerAt ?? job.start);
                store.memory.activate(scopeId, from);
                const project = store.bindProject(name, root, target, config.value.baseUrl, agentType, String(claim.name), false, native);
                store.db.prepare('UPDATE bindings SET captureStartsAt=? WHERE objectId=? AND spaceId=?').run(from, scopeId, target);
                store.directoryBindings.attach(scopeId, target, String(claim.name));
                if (claim.triggerSession && claim.triggerTurn)
                    store.creation.grantCreation(scopeId,target,String(claim.triggerSession),String(claim.triggerTurn));
                return project;
            }, !replacement);
        } finally {
            // A successful bind removed the placeholder. Preserve any receipt for local recovery.
            if (!this.closed) store.db.prepare(`UPDATE bindings SET status='unbound'
                WHERE objectId=? AND spaceId IS NULL AND status='creating' AND connectionId=?`)
                .run(scopeId, connection);
        }
    }
}
