import { appPrefix } from '../adapters/antigravity-app/projects.ts';
import { sidebarKey, sidebarAgent } from '../adapters/_shared/sidebar-project.ts';
import { recordTime } from './record-time.ts';
import { codexProjectKey, isCodexProjectKey } from '../adapters/codex-cli/projects.ts';
import { adapterConfigured } from '../adapters/installer.ts';
import { isoTime } from '../adapters/_shared/transcript.ts';
import { randomUUID } from 'node:crypto';
import { chmodSync } from 'node:fs';
import { directoryIdentity, directoryMissing } from './directory-identity.ts';
import { captureInstallation } from '../adapters/_shared/installation.ts';
import { basename, isAbsolute, resolve } from 'node:path';
import type { Store, Session } from './store.ts';

export interface MemoryScope {
    id: string;
    projectId: string;
    agentType: string;
    name: string;
    root: string;
    baseUrl: string;
    connectionId: string;
    spaceIds: string[];
    enabledAt: string | null;
}

/** A directory shares its Spaces. Each Agent keeps its own session and capture scope. */
export class MemoryScopes {
    private store: Store;
    readonly writable: boolean;
    constructor(store: Store, path?: string) {
        this.store = store;
        this.writable = path !== undefined;
        if (path === undefined) return;
        const columns = store.rows('PRAGMA table_info(project_agents)');
        const migrated = columns.some(column => column.name === 'id');
        if (!migrated && path !== ':memory:' && (store.row('SELECT id FROM sessions LIMIT 1') || store.row('SELECT objectId FROM bindings LIMIT 1'))) {
            const backup = `${path}.before-agent-bindings-${Date.now()}.sqlite`;
            store.db.prepare('VACUUM INTO ?').run(backup); chmodSync(backup, 0o600);
        }
        store.db.exec('BEGIN');
        try {
            if (!migrated) store.db.exec('ALTER TABLE project_agents ADD COLUMN id TEXT');
            if (!columns.some(column => column.name === 'localName')) store.db.exec('ALTER TABLE project_agents ADD COLUMN localName TEXT');
            if (!store.rows('PRAGMA table_info(bindings)').some(column => column.name === 'boundAt'))
                store.db.exec('ALTER TABLE bindings ADD COLUMN boundAt TEXT');
            for (const column of ['pendingSpaceId', 'captureStartsAt'])
                if (!store.rows('PRAGMA table_info(bindings)').some(item => item.name === column))
                    store.db.exec(`ALTER TABLE bindings ADD COLUMN ${column} TEXT`);
            store.db.exec(`CREATE UNIQUE INDEX IF NOT EXISTS project_agent_scope ON project_agents(id);
CREATE TABLE IF NOT EXISTS agent_capture_periods(
    agentType TEXT NOT NULL, startedAt TEXT NOT NULL, endedAt TEXT, installationId TEXT NOT NULL,
    PRIMARY KEY(agentType,startedAt));
CREATE UNIQUE INDEX IF NOT EXISTS active_agent_period ON agent_capture_periods(agentType) WHERE endedAt IS NULL;
CREATE TABLE IF NOT EXISTS capture_windows(id INTEGER PRIMARY KEY AUTOINCREMENT,scopeId TEXT NOT NULL,startedAt TEXT NOT NULL,endedAt TEXT);
CREATE UNIQUE INDEX IF NOT EXISTS capture_window_open ON capture_windows(scopeId) WHERE endedAt IS NULL;`);
            if (!migrated) {
                const time = new Date().toISOString();
                for (const association of store.rows('SELECT projectId,agentType FROM project_agents')) {
                    const projectId = String(association.projectId), agentType = String(association.agentType), id = this.insert(projectId, agentType);
                    // Only known Agent associations inherit a legacy project binding.
                    store.db.prepare(`INSERT INTO bindings(objectId,spaceId,baseUrl,name,status,boundAt)
SELECT ?,spaceId,baseUrl,name,status,CASE WHEN spaceId IS NULL THEN NULL ELSE ? END FROM bindings WHERE objectId=?`).run(id, time, projectId);
                    if (store.binding(id)?.spaceIds.length) this.activate(id, time);
                    for (const session of store.rows('SELECT s.id,s.taskId FROM sessions s JOIN tasks t ON t.id=s.taskId WHERE t.projectId=? AND s.agentType=?', projectId, agentType)) {
                        store.db.prepare('UPDATE sessions SET objectId=?,overview=NULL,overviewDelivered=0 WHERE id=?').run(id, String(session.id));
                        store.db.prepare('UPDATE tasks SET objectId=? WHERE id=?').run(id, String(session.taskId));
                        store.db.prepare('UPDATE batches SET objectId=? WHERE sessionId=?').run(id, String(session.id));
                    }
                }
                // Keep unknown legacy bindings for audit; they do not grant admission.
            }
            store.db.exec('COMMIT');
        } catch (error) { store.db.exec('ROLLBACK'); throw error; }
    }

    ensure(projectId: string, agentType: string): string {
        if (!agentType.trim()) throw new Error('Select an Agent');
        const known = this.store.row('SELECT id FROM project_agents WHERE projectId=? AND agentType=?', projectId, agentType);
        if (known?.id) return String(known.id);
        const id = this.insert(projectId, agentType);
        this.inherit(id, this.directory({id:projectId}));
        return id;
    }

    private insert(projectId: string, agentType: string) {
        const id = randomUUID();
        this.store.db.prepare(`INSERT INTO project_agents(projectId,agentType,id) VALUES(?,?,?)
ON CONFLICT(projectId,agentType) DO UPDATE SET id=excluded.id`).run(projectId, agentType, id);
        return id;
    }

    // Use the recorded identity for mutations, even when the directory has since moved.
    directory(project: { id: string } | { root: string }) {
        const identity = 'id' in project && project.id.startsWith(appPrefix) ? undefined : 'id' in project
            ? this.store.db.prepare('SELECT directoryKey,birthtimeNs FROM projects WHERE id=?').get(project.id)
            : directoryIdentity(project.root);
        return this.store.rows(`SELECT a.id,a.agentType,a.projectId FROM projects p JOIN project_agents a ON a.projectId=p.id
            WHERE a.id IS NOT NULL AND (p.id=? OR (a.agentType<>'antigravity-app' AND p.directoryKey=? AND p.birthtimeNs IS ?))
            AND (a.agentType<>'codex-cli' OR p.id LIKE 'codex-project:%' OR p.id LIKE 'codex-cli-project:%') ORDER BY a.rowid`,
            'id' in project ? project.id : null, identity?.directoryKey ? String(identity.directoryKey) : null,
            identity?.birthtimeNs ? String(identity.birthtimeNs) : null
        ) as unknown as Pick<MemoryScope,'id'|'agentType'|'projectId'>[];
    }

    directoryBinding(project: { id: string } | { root: string }) {
        for (const peer of this.directory(project)) {
            const binding = this.store.binding(peer.id);
            if (binding?.spaceIds.length && this.store.matchesConnection(binding.connectionId)) return binding;
        }
    }

    // Deliveries, history jobs and capture windows reference the Agent's own scope.
    // Copy only the active grants, preserving their original upload boundaries.
    inherit(id: string, members: {id:string}[]) {
        if (members.length < 2) return;
        const store = this.store;
        const current = store.binding(id);
        if (current?.status === 'creating') return;
        const rows = store.db.prepare(`SELECT b.*,c.startedAfter FROM bindings b
            LEFT JOIN create_space_boundaries c ON c.scopeId=b.objectId AND c.spaceId=b.spaceId AND c.connectionId=b.connectionId
            WHERE b.objectId IN (SELECT value FROM json_each(?)) AND b.spaceId IS NOT NULL AND b.status='bound'
            AND NOT EXISTS (SELECT 1 FROM bindings WHERE objectId=? AND spaceId=b.spaceId)
            ORDER BY b.boundAt,b.rowid`).all(JSON.stringify(members.map(peer => peer.id)),id);
        const connection = current?.connectionId ?? rows.find(row => store.matchesConnection(String(row.connectionId)))?.connectionId;
        const grants = rows.filter(row => row.connectionId === connection);
        if (!grants.length) return;
        store.db.exec('SAVEPOINT share_bindings');
        try {
            store.db.prepare('DELETE FROM bindings WHERE objectId=? AND spaceId IS NULL').run(id);
            const insert = store.db.prepare(`INSERT OR IGNORE INTO bindings(objectId,spaceId,baseUrl,name,status,boundAt,connectionId,captureStartsAt)
                VALUES(?,?,?,?,'bound',?,?,?)`);
            for (const row of grants) {
                const space = String(row.spaceId);
                if (!insert.run(id,space,row.baseUrl!,row.name!,row.boundAt!,row.connectionId!,row.captureStartsAt!).changes) continue;
                store.ensureProjectOverview(id,space);
                if (row.startedAfter === row.boundAt) store.creation.markBinding(id,space,String(row.baseUrl));
            }
            this.activate(id,String(grants[0]!.captureStartsAt ?? grants[0]!.boundAt));
            store.db.prepare('DELETE FROM auto_space_attempts WHERE scopeId=?').run(id);
            store.db.prepare('UPDATE project_agents SET revokedConnection=NULL WHERE id=?').run(id);
            store.db.prepare('UPDATE sessions SET overview=NULL,overviewDelivered=0 WHERE objectId=?').run(id);
            store.db.exec('RELEASE share_bindings');
        } catch (error) { store.db.exec('ROLLBACK TO share_bindings; RELEASE share_bindings'); throw error; }
    }

    syncProjectNames(agentType: string, projects: { root: string; name: string; hostProjectId?: string }[]) {
        // Codex projects can share a root. Only update existing, unambiguous associations.
        const names = Object.fromEntries(projects.map(p => [p.hostProjectId ? codexProjectKey(p.hostProjectId) : p.root, p.name]));
        this.store.db.prepare(`WITH known AS (
            SELECT CASE WHEN a.agentType='codex-cli' THEN p.id ELSE p.root END AS identity, MIN(a.id) AS id
            FROM project_agents a JOIN projects p ON p.id=a.projectId
            WHERE a.agentType=? GROUP BY identity HAVING COUNT(*)=1
        )
        UPDATE project_agents AS a SET localName=s.value
        FROM json_each(?) AS s JOIN known ON known.identity=s.key
        WHERE a.id=known.id AND a.localName IS NOT s.value`).run(agentType, JSON.stringify(names));
    }

    configured(agentType: string): boolean { return adapterConfigured(agentType, this.store.home); }

    get(id: string): MemoryScope | undefined {
        const scope = this.store.row('SELECT a.id,a.projectId,a.agentType,COALESCE(a.localName,p.name) AS name,p.root FROM project_agents a JOIN projects p ON p.id=a.projectId WHERE a.id=?', id);
        if (!scope || scope.agentType === 'codex-cli' && !isCodexProjectKey(String(scope.projectId))
            || scope.agentType === 'antigravity-app' && !String(scope.projectId).startsWith(appPrefix)) return undefined;
        const binding = this.store.binding(id);
        const open = this.store.row('SELECT startedAt FROM capture_windows WHERE scopeId=? AND endedAt IS NULL', id);
        return { ...scope, baseUrl: binding?.baseUrl ?? '', connectionId: binding?.connectionId ?? '', spaceIds: binding?.spaceIds ?? [], enabledAt: open && this.configured(String(scope.agentType)) ? String(open.startedAt) : null } as MemoryScope;
    }

    all(includeLocal = false): MemoryScope[] {
        return this.store.rows(`SELECT id FROM project_agents WHERE id IS NOT NULL AND (agentType<>'codex-cli' OR projectId LIKE 'codex-project:%' OR projectId LIKE 'codex-cli-project:%') AND (EXISTS(SELECT 1 FROM bindings WHERE objectId=project_agents.id) OR (? AND EXISTS(SELECT 1 FROM sessions WHERE objectId=project_agents.id))) ORDER BY projectId,agentType`,Number(includeLocal))
            .flatMap(row => { const scope = this.get(String(row.id)); return scope ? [scope] : []; });
    }

    // Manifest identity survives upgrades. Missing/partially written files suspend observation
    // without advancing a watermark. A fresh install carries a different installedAt.
    captureStart(agentType: string): string | undefined {
        const installation = captureInstallation(agentType, this.store.home);
        if (!installation) return;
        const prior = this.store.row('SELECT startedAt,installationId FROM agent_capture_periods WHERE agentType=? AND endedAt IS NULL', agentType);
        const identity = installation.installedAt;
        if (prior?.installationId === identity) return String(prior.startedAt);
        const start = installation.installedAt;
        if (this.writable) {
            this.store.db.prepare('UPDATE agent_capture_periods SET endedAt=? WHERE agentType=? AND endedAt IS NULL').run(start, agentType);
            this.store.db.prepare('INSERT OR IGNORE INTO agent_capture_periods VALUES(?,?,NULL,?)').run(agentType,start,identity);
        }
        return start;
    }

    // Local scopes intentionally carry no cloud credentials or destinations.
    local(agentType: string, cwd: string, create = true, nativeSessionId?: string, parent?: string): (MemoryScope & { enabledAt: string }) | undefined {
        if (!isAbsolute(cwd)) return;
        const enabledAt = this.captureStart(agentType);
        if (!enabledAt) return;
        const native = sidebarAgent(agentType) && nativeSessionId ? this.store.sidebarForSession(agentType, nativeSessionId, parent) : undefined;
        const root = native?.root ?? resolve(cwd), name = native?.name ?? (basename(root) || root);
        const project = sidebarAgent(agentType) ? native && (create && this.writable ? this.store.ensureSidebarProject(native,agentType,cwd) : { id: sidebarKey(agentType,native.id), root })
            : this.store.projectForDirectory(root) ?? (create && this.writable ? this.store.createProject(name,root) : undefined);
        if (project && this.store.directoryIssue(project.id)) return;
        const id = !project ? '' : create && this.writable ? this.ensure(project.id,agentType)
            : String(this.store.row('SELECT id FROM project_agents WHERE projectId=? AND agentType=?',project.id,agentType)?.id ?? '');
        return { id, agentType, projectId: project?.id ?? '', root: project?.root ?? root, name, enabledAt, spaceIds: [], connectionId: '', baseUrl: '' };
    }
    localSession(session: Pick<Session, 'objectId' | 'agentType' | 'cwd' | 'parentNativeSessionId' | 'nativeSessionId'>) {
        if (sidebarAgent(session.agentType)) return this.local(session.agentType, session.cwd, false, session.nativeSessionId, session.parentNativeSessionId ?? undefined);
        const scope = this.get(session.objectId);
        if (!scope || scope.agentType !== session.agentType || !this.ownsDirectory(session,scope)) return;
        return this.local(scope.agentType,scope.root);
    }
    accepts(scopeId: string, sourceTime?: string) {
        const scope = this.store.row('SELECT agentType FROM project_agents WHERE id=?', scopeId);
        const start = scope && this.captureStart(String(scope.agentType));
        const time = isoTime(sourceTime);
        return !!start && (!time || time >= start);
    }

    resolve(agentType: string, cwd: string, requireCurrentConnection = true, nativeSessionId?: string): MemoryScope | undefined {
        const native = nativeSessionId ? this.store.sidebarForSession(agentType,nativeSessionId) : undefined;
        if (!this.configured(agentType) || sidebarAgent(agentType) && !native) return;
        const root = native?.root ?? cwd;
        let project = native ? this.store.db.prepare('SELECT id,root FROM projects WHERE id=?').get(sidebarKey(agentType,native.id)) as {id:string;root:string} | undefined
            : this.store.projectForDirectory(root);
        if (project && this.store.directoryIssue(project.id)) return;
        // A stale or unverified Desktop assignment must not read the previous
        // directory's Space. A verified rename can leave the old path missing.
        if (agentType === 'codex-cli' && native && !native.cli && project && project.root !== root
            && !this.store.sessionDirectoryMatches({projectId:project.id,root:project.root},root)
            && (!directoryMissing(root) || this.store.codexProjects.multiRoots()?.get(project.id)?.includes(project.root))) return;
        let row = project && this.store.row('SELECT id FROM project_agents WHERE projectId=? AND agentType=?',project.id,agentType);
        if (!row && agentType !== 'antigravity-app' && this.writable && this.directoryBinding(project ?? {root})) {
            project ??= native ? this.store.ensureCodexProject(native,cwd) : this.store.createProject(basename(root) || root,root);
            row = {id:this.ensure(project.id,agentType)};
        }
        const scope = row?.id ? this.get(String(row.id)) : undefined;
        if (scope && native?.cli && this.store.codexProjects.cliRoot(nativeSessionId!)
            && !this.ownsDirectory({objectId:scope.id,nativeSessionId,cwd},scope)) return;
        return scope?.spaceIds.length && (!requireCurrentConnection || this.store.matchesConnection(scope.connectionId)) ? scope : undefined;
    }

    ownsDirectory(session: Pick<Session,'objectId'|'cwd'> & Partial<Pick<Session,'parentNativeSessionId'|'nativeSessionId'>>, scope: MemoryScope) {
        if (scope.agentType === 'antigravity-app') {
            const native = session.nativeSessionId && this.store.antigravityProjects.session(session.nativeSessionId);
            return !!native && sidebarKey(scope.agentType, native.id) === scope.projectId;
        }
        if (this.store.directoryIssue(scope.projectId)) return false;
        if (session.parentNativeSessionId || this.store.sessionDirectoryMatches(scope,session.cwd)) return true;
        // Only an existing session can prove ownership of an old, now missing path.
        return !!this.store.row(`SELECT 1 FROM sessions s JOIN project_agents a ON a.id=s.objectId JOIN projects p ON p.id=a.projectId
            WHERE s.objectId=? AND s.cwd=? AND p.id=? AND s.nativeSessionId=? AND p.directoryKey IS NOT NULL LIMIT 1`,session.objectId,session.cwd,scope.projectId,session.nativeSessionId ?? '')
            && directoryMissing(session.cwd);
    }

    forSession(session: Pick<Session, 'objectId' | 'agentType' | 'cwd'> & Partial<Pick<Session, 'parentNativeSessionId' | 'nativeSessionId'>>): MemoryScope | undefined {
        if (session.nativeSessionId && this.store.revokedSession(session.agentType, session.nativeSessionId)) return;
        const scope = this.get(session.objectId);
        if (sidebarAgent(session.agentType)) {
            const current = this.resolve(session.agentType, session.cwd, true, session.nativeSessionId);
            return current?.id === scope?.id ? current : undefined;
        }
        return scope?.agentType === session.agentType && this.ownsDirectory(session,scope)
            && this.configured(session.agentType) && scope.spaceIds.length && this.store.matchesConnection(scope.connectionId) ? scope : undefined;
    }

    allows(scopeId: string, sourceTime: string | undefined): boolean {
        const scope = this.get(scopeId);
        if (!sourceTime || !scope?.spaceIds.length || !this.configured(scope.agentType) || !this.store.matchesConnection(scope.connectionId)) return false;
        const milliseconds = Date.parse(sourceTime);
        if (!Number.isFinite(milliseconds)) return false;
        const time = new Date(milliseconds).toISOString();
        return !!this.store.row('SELECT id FROM capture_windows WHERE scopeId=? AND startedAt<=? AND endedAt IS NULL LIMIT 1', scopeId, time);
    }

    activate(scopeId: string, time: string) {
        if (!this.store.row('SELECT id FROM project_agents WHERE id=?', scopeId)) return;
        if (!this.store.row('SELECT id FROM capture_windows WHERE scopeId=? AND endedAt IS NULL', scopeId))
            this.store.db.prepare('INSERT INTO capture_windows(scopeId,startedAt) VALUES(?,?)').run(scopeId, time);
    }

    deactivate(scopeId: string, time: string) {
        this.store.db.prepare('UPDATE capture_windows SET endedAt=? WHERE scopeId=? AND endedAt IS NULL').run(time, scopeId);
    }

    recordTime(raw: unknown) { return recordTime(raw); }
}
