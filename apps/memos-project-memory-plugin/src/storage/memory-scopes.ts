import { adapterConfigured } from '../adapters/installer.ts';
import { isoTime } from '../adapters/_shared/transcript.ts';
import { randomUUID } from 'node:crypto';
import { chmodSync, realpathSync } from 'node:fs';
import { sep } from 'node:path';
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

/** A project is discoverable independently; only its Agent binding admits memory work. */
export class MemoryScopes {
    private store: Store;
    constructor(store: Store, path?: string) {
        this.store = store;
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
CREATE TABLE IF NOT EXISTS capture_windows(id INTEGER PRIMARY KEY AUTOINCREMENT,scopeId TEXT NOT NULL,startedAt TEXT NOT NULL,endedAt TEXT);
CREATE UNIQUE INDEX IF NOT EXISTS capture_window_open ON capture_windows(scopeId) WHERE endedAt IS NULL;`);
            if (!migrated) {
                const time = new Date().toISOString();
                for (const association of store.rows('SELECT projectId,agentType FROM project_agents')) {
                    const projectId = String(association.projectId), agentType = String(association.agentType), id = this.ensure(projectId, agentType);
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
        const id = randomUUID();
        this.store.db.prepare(`INSERT INTO project_agents(projectId,agentType,id) VALUES(?,?,?)
ON CONFLICT(projectId,agentType) DO UPDATE SET id=excluded.id`).run(projectId, agentType, id);
        return id;
    }

    syncDoubaoNames(projects: { root: string; name: string }[]) {
        // A complete snapshot may rename an existing association, never create one.
        this.store.db.prepare(`WITH known AS (
            SELECT root, MIN(a.id) AS id FROM project_agents a JOIN projects p ON p.id=a.projectId
            WHERE a.agentType='doubao-work' GROUP BY root HAVING COUNT(*)=1
        )
        UPDATE project_agents AS a SET localName=s.value->>'$.name'
        FROM json_each(?) AS s JOIN known ON known.root=s.value->>'$.root'
        WHERE a.id=known.id AND a.localName IS NOT (s.value->>'$.name')`).run(JSON.stringify(projects));
    }

    configured(agentType: string): boolean { return adapterConfigured(agentType, this.store.home); }

    get(id: string): MemoryScope | undefined {
        const scope = this.store.row('SELECT a.id,a.projectId,a.agentType,COALESCE(a.localName,p.name) AS name,p.root FROM project_agents a JOIN projects p ON p.id=a.projectId WHERE a.id=?', id);
        if (!scope) return undefined;
        const binding = this.store.binding(id);
        const open = this.store.row('SELECT startedAt FROM capture_windows WHERE scopeId=? AND endedAt IS NULL', id);
        return { ...scope, baseUrl: binding?.baseUrl ?? '', connectionId: binding?.connectionId ?? '', spaceIds: binding?.spaceIds ?? [], enabledAt: open && this.configured(String(scope.agentType)) ? String(open.startedAt) : null } as MemoryScope;
    }

    all(): MemoryScope[] {
        return this.store.rows('SELECT id FROM project_agents WHERE id IS NOT NULL AND EXISTS(SELECT 1 FROM bindings WHERE objectId=project_agents.id) ORDER BY projectId,agentType')
            .map(row => this.get(String(row.id))!);
    }

    resolve(agentType: string, cwd: string, requireCurrentConnection = true): MemoryScope | undefined {
        let projectId = this.store.projectForDirectory(cwd, agentType)?.id;
        if (agentType === 'workbuddy') {
            try {
                const directory = realpathSync.native(cwd);
                let depth = 0;
                for (const project of this.store.rows('SELECT id,root FROM projects ORDER BY CASE WHEN id=? THEN 0 ELSE 1 END,createdAt,rowid', projectId ?? null)) {
                    try {
                        const root = realpathSync.native(String(project.root));
                        if (root.length > depth && (directory === root || directory.startsWith(root.endsWith(sep) ? root : root + sep))) {
                            projectId = String(project.id); depth = root.length;
                        }
                    } catch { /* An unavailable directory cannot establish a new match. */ }
                }
                if (!depth) projectId = undefined;
            } catch { /* Keep the existing path lookup when the source directory is unavailable. */ }
        }
        if (!projectId) return undefined;
        const row = this.store.row('SELECT id FROM project_agents WHERE projectId=? AND agentType=?', projectId, agentType);
        const scope = row?.id ? this.get(String(row.id)) : undefined;
        return scope?.spaceIds.length && this.configured(agentType) && (!requireCurrentConnection || this.store.matchesConnection(scope.connectionId)) ? scope : undefined;
    }

    forSession(session: Pick<Session, 'objectId' | 'agentType'>): MemoryScope | undefined {
        const scope = this.get(session.objectId);
        return scope?.agentType === session.agentType && this.configured(session.agentType) && scope.spaceIds.length && this.store.matchesConnection(scope.connectionId) ? scope : undefined;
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

    recordTime(raw: unknown): string | undefined {
        if (!raw || typeof raw !== 'object') return undefined;
        const value = raw as Record<string, any>;
        return [value.createdAt, value.message?.chat_time, value.chat_time, value.timestamp, value.time?.created, value.time,
            value.payload?.timestamp, value.message?.timestamp, value.message?.createdAt, value.data?.timestamp,
            value.data?.message?.timestamp, value.info?.time?.created].map(isoTime).find(Boolean);
    }
}
