import { randomUUID } from 'node:crypto';
import { chmodSync } from 'node:fs';
import { isAbsolute, resolve } from 'node:path';
import type { Store } from './store.ts';
import { profiles } from '../adapters/registry.ts';

export interface CreationIdentity {
    agentType: string;
    nativeSessionId: string;
    cwd: string;
    event: string;
    nativeTurnId?: string;
    turnKey?: string;
    parentNativeSessionId?: string;
    createdAt?: string;
}
export interface CreationContext {
    token: string;
    agentType: string;
    nativeSessionId: string;
    cwd: string;
    nativeTurnId: string;
    nativeAnswerId: string | null;
    startedAt: string;
    endedAt: string | null;
    current: number;
    state: string;
    request: string | null;
    result: string | null;
}

/** Identity-only records are independent of the consent-gated task/session tables. */
export class CreateContexts {
    private store: Store;
    constructor(store: Store, path?: string) {
        this.store = store;
        if (path === undefined) return;
        if (!store.row("SELECT 1 FROM sqlite_master WHERE name='create_contexts'") && path !== ':memory:'
            && (store.row('SELECT 1 FROM sessions LIMIT 1') || store.row('SELECT 1 FROM bindings LIMIT 1'))) {
            const backup = `${path}.before-create-contexts-${Date.now()}.sqlite`;
            store.db.prepare('VACUUM INTO ?').run(backup); chmodSync(backup, 0o600);
        }
        store.db.exec(`CREATE TABLE IF NOT EXISTS create_hosts(agentType TEXT NOT NULL,nativeSessionId TEXT NOT NULL,cwd TEXT NOT NULL,parentNativeSessionId TEXT,PRIMARY KEY(agentType,nativeSessionId));
CREATE TABLE IF NOT EXISTS create_contexts(token TEXT PRIMARY KEY,agentType TEXT NOT NULL,nativeSessionId TEXT NOT NULL,cwd TEXT NOT NULL,nativeTurnId TEXT NOT NULL,startedAt TEXT NOT NULL,endedAt TEXT,current INTEGER NOT NULL DEFAULT 1,state TEXT NOT NULL DEFAULT 'ready',request TEXT,result TEXT,nativeAnswerId TEXT,UNIQUE(agentType,nativeSessionId,nativeTurnId));
CREATE UNIQUE INDEX IF NOT EXISTS create_current ON create_contexts(agentType,nativeSessionId) WHERE current=1;
CREATE TABLE IF NOT EXISTS create_space_boundaries(scopeId TEXT NOT NULL,spaceId TEXT NOT NULL,baseUrl TEXT NOT NULL,startedAfter TEXT NOT NULL,PRIMARY KEY(scopeId,spaceId,baseUrl));
CREATE TABLE IF NOT EXISTS creation_upload_grants(
 scopeId TEXT NOT NULL,spaceId TEXT NOT NULL,connectionId TEXT NOT NULL,boundAt TEXT NOT NULL,
 nativeSessionId TEXT NOT NULL,nativeTurnId TEXT NOT NULL,
 PRIMARY KEY(scopeId,spaceId,nativeSessionId,nativeTurnId),
 FOREIGN KEY(scopeId,spaceId) REFERENCES bindings(objectId,spaceId) ON DELETE CASCADE);
`);
        if (!store.rows('PRAGMA table_info(create_contexts)').some(column => column.name === 'nativeAnswerId'))
            store.db.exec('ALTER TABLE create_contexts ADD COLUMN nativeAnswerId TEXT');
        if (!store.rows('PRAGMA table_info(create_hosts)').some(column => column.name === 'overviewDelivered'))
            store.db.exec('ALTER TABLE create_hosts ADD COLUMN overviewDelivered INTEGER NOT NULL DEFAULT 0');
    }
    observe(input: CreationIdentity, nativeAnswerId?: string): { createContext: string } {
        if (!input || typeof input.agentType !== 'string' || !profiles.some(profile => profile.agentId === input.agentType)
            || typeof input.nativeSessionId !== 'string' || !input.nativeSessionId.trim()
            || typeof input.cwd !== 'string' || !isAbsolute(input.cwd)
            || !['session-start', 'turn-start', 'trace-available', 'turn-end', 'session-end'].includes(input.event))
            throw new Error('Creation context lacks reliable host identity or a project directory');
        const observed = !input.parentNativeSessionId && (input.event === 'session-start' || input.event === 'turn-start')
            ? this.store.observeDirectory(input.agentType,input.cwd,input.nativeSessionId) : undefined;
        const known = this.store.row('SELECT s.cwd,COALESCE(a.projectId,t.projectId) AS projectId FROM sessions s JOIN tasks t ON t.id=s.taskId LEFT JOIN project_agents a ON a.id=s.objectId WHERE s.agentType=? AND s.nativeSessionId=?', input.agentType, input.nativeSessionId);
        const parent = typeof input.parentNativeSessionId === 'string' ? this.store.row('SELECT cwd FROM create_hosts WHERE agentType=? AND nativeSessionId=?', input.agentType, input.parentNativeSessionId) : undefined;
        const root = observed && (!known || known.projectId === observed.id) ? observed.root : known?.cwd;
        this.store.db.prepare('INSERT OR IGNORE INTO create_hosts(agentType,nativeSessionId,cwd,parentNativeSessionId,receivedAt) VALUES(?,?,?,?,?)')
            .run(input.agentType, input.nativeSessionId, String(parent?.cwd ?? root ?? resolve(input.cwd)), input.parentNativeSessionId ?? null, new Date().toISOString());
        const host = this.store.row('SELECT cwd FROM create_hosts WHERE agentType=? AND nativeSessionId=?', input.agentType, input.nativeSessionId)!;
        const key = input.nativeTurnId ?? input.turnKey;
        if (input.event === 'turn-start') {
            if (typeof key !== 'string' || !key.trim()) throw new Error('Creation context lacks the current user-turn identity');
            const prior = this.store.row('SELECT * FROM create_contexts WHERE agentType=? AND nativeSessionId=? AND nativeTurnId=?', input.agentType, input.nativeSessionId, key);
            if (prior && !prior.current) return { createContext: '' };
            if (!prior) {
                const time = input.createdAt && Number.isFinite(Date.parse(input.createdAt)) ? new Date(input.createdAt).toISOString() : new Date().toISOString();
                const latest = this.store.row('SELECT startedAt FROM create_contexts WHERE agentType=? AND nativeSessionId=? ORDER BY startedAt DESC LIMIT 1', input.agentType, input.nativeSessionId);
                if (latest && time < String(latest.startedAt)) return { createContext: '' };
                if (!input.parentNativeSessionId && (input.agentType !== 'codex-cli' || observed)) {
                    host.cwd = observed?.root ?? resolve(input.cwd);
                    this.store.db.prepare('UPDATE create_hosts SET cwd=?,overviewDelivered=0 WHERE agentType=? AND nativeSessionId=? AND cwd<>?')
                        .run(String(host.cwd),input.agentType,input.nativeSessionId,String(host.cwd));
                }
                this.store.db.prepare('UPDATE create_contexts SET current=0,endedAt=COALESCE(endedAt,?) WHERE agentType=? AND nativeSessionId=? AND endedAt IS NULL').run(time, input.agentType, input.nativeSessionId);
                this.store.db.prepare('INSERT INTO create_contexts(token,agentType,nativeSessionId,cwd,nativeTurnId,startedAt,nativeAnswerId) VALUES(?,?,?,?,?,?,?)')
                    .run(randomUUID(), input.agentType, input.nativeSessionId, String(host.cwd), key, time, nativeAnswerId ?? null);
            }
        }
        if (input.event === 'session-end' || input.event === 'turn-end') {
            const time = input.createdAt && Number.isFinite(Date.parse(input.createdAt)) ? new Date(input.createdAt).toISOString() : new Date().toISOString();
            this.store.db.prepare('UPDATE create_contexts SET current=0,endedAt=COALESCE(endedAt,?) WHERE agentType=? AND nativeSessionId=? AND current=1 AND startedAt<=? AND (? IS NULL OR nativeTurnId=?)')
                .run(time, input.agentType, input.nativeSessionId, time, key ?? null, key ?? null);
        }
        const current = this.store.row('SELECT token FROM create_contexts WHERE agentType=? AND nativeSessionId=? AND current=1 AND (? IS NULL OR nativeTurnId=?)', input.agentType, input.nativeSessionId, key ?? null, key ?? null);
        const token = current ? String(current.token) : '';
        return { createContext: token };
    }
    get(token: string): CreationContext | undefined {
        const context = this.store.row('SELECT * FROM create_contexts WHERE token=? AND current=1 AND endedAt IS NULL', token) as unknown as CreationContext | undefined;
        if (!context || context.agentType === 'doubao-work') return context;
        const mapped = context.agentType === 'codex-cli'
            ? this.store.contextForCodex(context.nativeSessionId, context.nativeTurnId) : undefined;
        const turn = mapped ? this.store.row('SELECT completedAt FROM turns WHERE id=?', mapped.conversationId)
            : this.store.row(`SELECT t.completedAt FROM sessions s JOIN turns t ON t.sessionId=s.id
                WHERE s.agentType=? AND s.nativeSessionId=? AND t.nativeKey=turn_key(?)`, context.agentType, context.nativeSessionId, context.nativeTurnId);
        return turn?.completedAt ? undefined : context;
    }
    memoryTurn(context: CreationContext) {
        const known = this.store.row(`SELECT s.id AS sessionId,t.id AS conversationId,t.completedAt FROM sessions s JOIN turns t ON t.sessionId=s.id
            WHERE s.agentType=? AND s.nativeSessionId=? AND t.nativeKey=turn_key(?)`, context.agentType, context.nativeSessionId, context.nativeTurnId);
        if (known) return known.completedAt ? undefined : { sessionId: String(known.sessionId), conversationId: String(known.conversationId) };
        // A host-verified native answer runs without a turn-start hook. Register it only when project memory is used.
        if (!context.nativeAnswerId) return;
        const scope = this.store.memory.resolve(context.agentType, context.cwd, true, context.nativeSessionId);
        if (!scope) return;
        const session = this.store.registerSession(context);
        if (session.objectId !== scope.id || !this.store.memory.ownsDirectory(session,scope)) return;
        return { sessionId: session.id, conversationId: this.store.startTurn(session.id, context.nativeTurnId).id };
    }
    private turnIdentity(sessionId: string, conversationId: string) {
        const session = this.store.session(sessionId);
        const turn = this.store.row('SELECT nativeKey,createdAt,completedAt FROM turns WHERE id=? AND sessionId=?', conversationId, sessionId);
        if (!session || !turn) return undefined;
        const round = this.store.row('SELECT rootTurnId,startedAt,completedAt FROM codex_rounds WHERE conversationId=?', conversationId);
        const context = this.store.row('SELECT startedAt,state FROM create_contexts WHERE agentType=? AND nativeSessionId=? AND nativeTurnId=?', session.agentType, session.nativeSessionId, String(round?.rootTurnId ?? turn.nativeKey));
        const first = this.store.row("SELECT coalesce(json_extract(message,'$.chat_time'),receivedAt) AS time FROM traces WHERE sessionId=? AND conversationId=? AND json_extract(message,'$.role')='user' ORDER BY id LIMIT 1", sessionId, conversationId);
        const time = context?.startedAt ?? round?.startedAt ?? first?.time;
        return { session, nativeTurnId: String(round?.rootTurnId ?? turn.nativeKey), time: time ? String(time) : undefined,
            completedAt: round?.completedAt ?? turn.completedAt, registered: !!context };
    }
    grantCreation(scopeId: string, spaceId: string, session: string, turn?: string) {
        if (!turn) return;
        this.store.db.prepare(`INSERT OR REPLACE INTO creation_upload_grants
            SELECT objectId,spaceId,connectionId,boundAt,?,? FROM bindings WHERE objectId=? AND spaceId=?`)
            .run(session,turn,scopeId,spaceId);
    }
    granted(sessionId: string, conversationId: string, spaceId: string) {
        return !!this.store.row(`SELECT 1 FROM sessions s JOIN turns u ON u.sessionId=s.id
            JOIN creation_upload_grants g ON g.scopeId=coalesce(u.scopeId,s.objectId) AND g.nativeSessionId=s.nativeSessionId
            JOIN bindings b ON b.objectId=g.scopeId AND b.spaceId=g.spaceId
                AND b.connectionId=g.connectionId AND b.boundAt=g.boundAt
            WHERE s.id=? AND u.id=? AND g.spaceId=? AND u.nativeKey=turn_key(g.nativeTurnId)`,sessionId,conversationId,spaceId);
    }
    markBinding(scopeId: string, spaceId: string, baseUrl: string) {
        const binding = this.store.row('SELECT boundAt,connectionId FROM bindings WHERE objectId=? AND spaceId=? AND baseUrl=?', scopeId, spaceId, baseUrl);
        if (!binding?.boundAt) throw new Error('The post-creation binding boundary is missing');
        this.store.db.prepare('INSERT OR REPLACE INTO create_space_boundaries(scopeId,spaceId,baseUrl,connectionId,startedAfter) VALUES(?,?,?,?,?)').run(scopeId, spaceId, baseUrl, String(binding.connectionId), String(binding.boundAt));
    }
    liveRowsAllowed(sessionId: string, spaceId: string, baseUrl: string, rows: { conversationId?: unknown }[]): boolean {
        const first = rows[0]?.conversationId;
        const session = this.store.session(sessionId,typeof first === 'string' ? first : undefined);
        if (!session) return false;
        const boundary = this.store.row('SELECT startedAfter FROM create_space_boundaries WHERE scopeId=? AND spaceId=? AND connectionId=?', session.objectId, spaceId, this.store.connectionId(baseUrl));
        const ids = new Set(rows.map(row => row.conversationId));
        for (const id of ids) {
            if (typeof id === 'string' && this.granted(sessionId,id,spaceId)) continue;
            const turn = boundary && typeof id === 'string' ? this.turnIdentity(sessionId, id) : undefined;
            if (boundary && (!turn?.time || Date.parse(turn.time) <= Date.parse(String(boundary.startedAfter)))) return false;
        }
        return !boundary || !!rows.length;
    }
}
