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
CREATE TABLE IF NOT EXISTS create_turn_exclusions(agentType TEXT NOT NULL,nativeSessionId TEXT NOT NULL,nativeTurnId TEXT NOT NULL,token TEXT NOT NULL,PRIMARY KEY(agentType,nativeSessionId,nativeTurnId));`);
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
        const known = this.store.row('SELECT cwd FROM sessions WHERE agentType=? AND nativeSessionId=?', input.agentType, input.nativeSessionId);
        const parent = typeof input.parentNativeSessionId === 'string' ? this.store.row('SELECT cwd FROM create_hosts WHERE agentType=? AND nativeSessionId=?', input.agentType, input.parentNativeSessionId) : undefined;
        this.store.db.prepare('INSERT OR IGNORE INTO create_hosts(agentType,nativeSessionId,cwd,parentNativeSessionId) VALUES(?,?,?,?)')
            .run(input.agentType, input.nativeSessionId, String(known?.cwd ?? parent?.cwd ?? resolve(input.cwd)), input.parentNativeSessionId ?? null);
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
        const scope = this.store.memory.resolve(context.agentType, context.cwd);
        if (!scope) return;
        const session = this.store.registerSession(context);
        if (session.objectId !== scope.id || session.cwd !== scope.root) return;
        return { sessionId: session.id, conversationId: this.store.startTurn(session.id, context.nativeTurnId).id };
    }
    private hasExclusions(agentType: string, nativeSessionId: string): boolean {
        const seen = new Set<string>();
        while (nativeSessionId && !seen.has(nativeSessionId)) {
            seen.add(nativeSessionId);
            if (this.store.row("SELECT 1 FROM create_contexts WHERE agentType=? AND nativeSessionId=? AND state<>'ready' LIMIT 1", agentType, nativeSessionId)) return true;
            const host = this.store.row('SELECT parentNativeSessionId FROM create_hosts WHERE agentType=? AND nativeSessionId=?', agentType, nativeSessionId);
            const session = host?.parentNativeSessionId ? undefined : this.store.row('SELECT parentNativeSessionId FROM sessions WHERE agentType=? AND nativeSessionId=?', agentType, nativeSessionId);
            nativeSessionId = String(host?.parentNativeSessionId ?? session?.parentNativeSessionId ?? '');
        }
        return false;
    }
    excluded(agentType: string, nativeSessionId: string, nativeTurnId?: string, sourceTime?: string): boolean {
        const origin = nativeSessionId;
        if (nativeTurnId && this.store.row('SELECT 1 FROM create_turn_exclusions WHERE agentType=? AND nativeSessionId=? AND nativeTurnId=?', agentType, origin, nativeTurnId)) return true;
        const seen = new Set<string>();
        while (nativeSessionId && !seen.has(nativeSessionId)) {
            seen.add(nativeSessionId);
            const rows = this.store.rows("SELECT token,nativeTurnId,nativeAnswerId,startedAt,endedAt FROM create_contexts WHERE agentType=? AND nativeSessionId=? AND state<>'ready'", agentType, nativeSessionId);
            // Native question/answer evidence supplies the exact turn, even if no command runs in the following turn.
            const match = rows.find(row => nativeTurnId === row.nativeTurnId || !row.nativeAnswerId && sourceTime && Date.parse(sourceTime) >= Date.parse(String(row.startedAt))
                && (!row.endedAt || Date.parse(sourceTime) < Date.parse(String(row.endedAt))));
            if (match) {
                if (nativeTurnId) this.store.db.prepare('INSERT OR IGNORE INTO create_turn_exclusions VALUES(?,?,?,?)').run(agentType, origin, nativeTurnId, String(match.token));
                return true;
            }
            const host = this.store.row('SELECT parentNativeSessionId FROM create_hosts WHERE agentType=? AND nativeSessionId=?', agentType, nativeSessionId);
            const session = host?.parentNativeSessionId ? undefined : this.store.row('SELECT parentNativeSessionId FROM sessions WHERE agentType=? AND nativeSessionId=?', agentType, nativeSessionId);
            nativeSessionId = String(host?.parentNativeSessionId ?? session?.parentNativeSessionId ?? '');
        }
        return false;
    }
    private turnIdentity(sessionId: string, conversationId: string) {
        const session = this.store.session(sessionId);
        const turn = this.store.row('SELECT nativeKey,createdAt,completedAt FROM turns WHERE id=? AND sessionId=?', conversationId, sessionId);
        if (!session || !turn) return undefined;
        const round = this.store.row('SELECT rootTurnId,startedAt,completedAt FROM codex_rounds WHERE conversationId=?', conversationId);
        const context = this.store.row('SELECT startedAt,state FROM create_contexts WHERE agentType=? AND nativeSessionId=? AND nativeTurnId=?', session.agentType, session.nativeSessionId, String(round?.rootTurnId ?? turn.nativeKey));
        const first = this.store.row("SELECT coalesce(json_extract(message,'$.chat_time'),createdAt) AS time FROM traces WHERE sessionId=? AND conversationId=? AND json_extract(message,'$.role')='user' ORDER BY id LIMIT 1", sessionId, conversationId);
        const time = context?.startedAt ?? round?.startedAt ?? first?.time;
        return { session, nativeTurnId: String(round?.rootTurnId ?? turn.nativeKey), time: time ? String(time) : undefined,
            completedAt: round?.completedAt ?? turn.completedAt, registered: !!context };
    }
    recordExcluded(sessionId: string, nativeTurnId: string | undefined, sourceTime: string | undefined): boolean {
        const session = this.store.session(sessionId);
        if (!session) return false;
        if (!this.hasExclusions(session.agentType, session.nativeSessionId)) return false;
        const turn = nativeTurnId ? this.store.row('SELECT id FROM turns WHERE sessionId=? AND nativeKey=turn_key(?)', sessionId, nativeTurnId)
            : session.currentTurnId ? { id: session.currentTurnId } : undefined;
        if (turn && this.turnIdentity(sessionId, String(turn.id))?.time) return this.turnExcluded(sessionId, String(turn.id));
        return this.excluded(session.agentType, session.nativeSessionId, nativeTurnId, sourceTime);
    }
    turnExcluded(sessionId: string, conversationId: string): boolean {
        const session = this.store.session(sessionId);
        if (!session || !this.hasExclusions(session.agentType, session.nativeSessionId)) return false;
        const turn = this.turnIdentity(sessionId, conversationId);
        if (!turn) return false;
        if (this.excluded(turn.session.agentType, turn.session.nativeSessionId, turn.nativeTurnId, turn.time)) return true;
        if (turn.registered) return false;
        // A prompt Hook can run after the source-native round has already begun.
        // Reconcile that execution interval once, then retain its exact identity
        // so late records cannot be reassigned when the next prompt arrives.
        if (!turn.time) return false;
        const start = Date.parse(turn.time), end = turn.completedAt ? Date.parse(String(turn.completedAt)) : Infinity;
        const nextUser = this.store.rows("SELECT coalesce(json_extract(message,'$.chat_time'),createdAt) AS time FROM traces WHERE sessionId=? AND conversationId<>? AND json_extract(message,'$.role')='user'", sessionId, conversationId)
            .reduce((next, row) => { const value = Date.parse(String(row.time)); return value > start ? Math.min(next, value) : next; }, Infinity);
        // A context already matched to another native turn cannot identify this one, even when timestamps tie.
        const context = this.store.rows(`SELECT c.token,c.startedAt,c.state FROM create_contexts c WHERE c.agentType=? AND c.nativeSessionId=? AND c.nativeAnswerId IS NULL
            AND NOT EXISTS (SELECT 1 FROM turns u WHERE u.sessionId=? AND u.nativeKey=turn_key(c.nativeTurnId) AND u.id<>?) ORDER BY c.startedAt`,
            turn.session.agentType, turn.session.nativeSessionId, sessionId, conversationId)
            .find(context => Date.parse(String(context.startedAt)) >= start && Date.parse(String(context.startedAt)) < nextUser
                && (end < start || Date.parse(String(context.startedAt)) <= end));
        if (!context || context.state === 'ready') return false;
        this.store.db.prepare('INSERT OR IGNORE INTO create_turn_exclusions VALUES(?,?,?,?)').run(turn.session.agentType, turn.session.nativeSessionId, turn.nativeTurnId, String(context.token));
        return true;
    }
    markBinding(scopeId: string, spaceId: string, baseUrl: string) {
        const binding = this.store.row('SELECT boundAt,connectionId FROM bindings WHERE objectId=? AND spaceId=? AND baseUrl=?', scopeId, spaceId, baseUrl);
        if (!binding?.boundAt) throw new Error('The post-creation binding boundary is missing');
        this.store.db.prepare('INSERT OR REPLACE INTO create_space_boundaries(scopeId,spaceId,baseUrl,connectionId,startedAfter) VALUES(?,?,?,?,?)').run(scopeId, spaceId, baseUrl, String(binding.connectionId), String(binding.boundAt));
    }
    liveRowsAllowed(sessionId: string, spaceId: string, baseUrl: string, rows: { conversationId?: unknown }[]): boolean {
        const session = this.store.session(sessionId);
        if (!session) return false;
        const boundary = this.store.row('SELECT startedAfter FROM create_space_boundaries WHERE scopeId=? AND spaceId=? AND connectionId=?', session.objectId, spaceId, this.store.connectionId(baseUrl));
        const ids = new Set(rows.map(row => row.conversationId));
        for (const id of ids) {
            if (typeof id === 'string' && this.turnExcluded(sessionId, id)) return false;
            const turn = boundary && typeof id === 'string' ? this.turnIdentity(sessionId, id) : undefined;
            if (boundary && (!turn?.time || Date.parse(turn.time) <= Date.parse(String(boundary.startedAfter)))) return false;
        }
        return !boundary || !!rows.length;
    }
}
