import { omitCodexPrefix, rememberCodexPrefix, sourceCutoff } from './source-retention.ts';
import { isoTime, object } from '../adapters/_shared/transcript.ts';
import { isAnswer } from './turn-capture.ts';
import { encodeTraceRaw, readTrace } from './trace-content.ts';
import { filterBindRecords, isTraceControl } from '../adapters/_shared/bind-records.ts';
import { hasTaskContent } from '../adapters/_shared/message-content.ts';
import { normalizeTaskTrace } from '../adapters/_shared/task-trace.ts';
import { createHash, randomUUID } from 'node:crypto';
import { chmodSync } from 'node:fs';
import { basename, isAbsolute, resolve } from 'node:path';
import { codexReaderVersion, type CodexReaderState, type CodexRecord, type CodexSnapshot, type CodexTurn, type CodexSourceKind } from '../adapters/codex-cli/types.ts';
import type { Message } from '../adapters/types.ts';
import type { Store, Session } from './store.ts';
import { hasCodexActivity, matchesCodexChild, restoreCodexReader } from '../adapters/codex-cli/rollout.ts';
import { internalId } from './internal-ids.ts';
import { orderTraceRecords } from './trace-order.ts';

type Row = Record<string, unknown>;
type TraceRow = Row & { message: Message };
interface Source { sourcePath: string; nativeSessionId: string; cwd: string; parentNativeSessionId?: string; agentPath?: string; sourceKind: CodexSourceKind; startedAt?: string; gaps: string[] }
interface Execution extends Omit<CodexTurn, 'records'> { nativeSessionId: string; agentPath?: string; ownerSessionId?: string; conversationId?: string }
const now = () => new Date().toISOString();
const messageDigest = (encoded: string) => createHash('sha256').update(encoded).digest('hex');
const hash = (value: unknown) => messageDigest(JSON.stringify(value));
type StoredRecord = CodexRecord & { traceId?: number; messageHash?: string; rawRef?: number };
// Indices are part of the checkpoint format. Only share content with the verified message.
const rawPaths = [['message','content'], ['payload','item','message','content'], ['payload','output'], ['payload','content']];
function compactRaw(raw: unknown, content: Message['content']) {
    // A null placeholder and the rawRef field cost 15 bytes.
    if (typeof content === 'string' && content.length <= 13) return;
    for (const [rawRef, path] of rawPaths.entries()) {
        const value = path.reduce<unknown>((item, key) => object(item)[key], raw);
        if (Array.isArray(content)) {
            if (!Array.isArray(value)) continue;
            const encoded = JSON.stringify(content);
            if (encoded.length <= 15 || encoded !== JSON.stringify(value)) continue;
        } else if (value !== content) continue;
        const copy = { ...object(raw) };
        let parent = copy;
        for (const key of path.slice(0, -1)) parent = parent[key] = { ...object(parent[key]) };
        parent[path.at(-1)!] = null;
        return { raw: copy, rawRef };
    }
}
const canReference = (turn: CodexTurn) => turn.status === 'completed' && !turn.gaps.length && turn.records.length > 0;
const traceKey = (snapshot: CodexSnapshot, record: CodexRecord) =>
    internalId('source', 'codex:v2:' + JSON.stringify([record.originSessionId || snapshot.nativeSessionId, record.sourceId]));
const minimum = (values: (string | undefined | null)[]) => values.filter((value): value is string => !!value).sort()[0];
const maximum = (values: (string | undefined | null)[]) => values.filter((value): value is string => !!value).sort().at(-1);
const executionKey = (session: string, turn: string) => JSON.stringify([session, turn]);
const incompleteRound = 'Codex 整轮轨迹尚未收齐';
const terminal = (status: string) => ['completed', 'failed', 'cancelled', 'interrupted'].includes(status);

/** Codex source identities and completeness are isolated from other adapters' capture rules. */
export class CodexStorage {
    store: Store;
    constructor(store: Store, path?: string) {
        this.store = store;
        if (path === undefined) return;
        const exists = store.row("SELECT name FROM sqlite_master WHERE type='table' AND name='codex_rounds'");
        if (!exists && path !== ':memory:' && store.row("SELECT id FROM sessions WHERE agentType='codex-cli' LIMIT 1")) {
            const backup = `${path}.before-codex-rounds-${Date.now()}.sqlite`;
            store.db.prepare('VACUUM INTO ?').run(backup); chmodSync(backup, 0o600);
        }
        store.db.exec(`
CREATE TABLE IF NOT EXISTS codex_source_meta(sourcePath TEXT PRIMARY KEY,nativeSessionId TEXT NOT NULL,cwd TEXT NOT NULL,parentNativeSessionId TEXT,agentPath TEXT,sourceKind TEXT NOT NULL,startedAt TEXT,gaps TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS codex_execution_sources(sourcePath TEXT NOT NULL,nativeSessionId TEXT NOT NULL,nativeTurnId TEXT NOT NULL,rootTurnId TEXT NOT NULL,parentTurnId TEXT,startedAt TEXT,completedAt TEXT,status TEXT NOT NULL,expectedChildren TEXT NOT NULL,gaps TEXT NOT NULL,PRIMARY KEY(sourcePath,nativeSessionId,nativeTurnId));
CREATE TABLE IF NOT EXISTS codex_event_meta(sourceId TEXT PRIMARY KEY,traceId INTEGER NOT NULL UNIQUE REFERENCES traces(id),originSessionId TEXT NOT NULL,nativeTurnId TEXT NOT NULL,rootTurnId TEXT NOT NULL,sourceOrdinal INTEGER NOT NULL,agentPath TEXT);
CREATE TABLE IF NOT EXISTS codex_event_sources(sourcePath TEXT NOT NULL,sourceId TEXT NOT NULL,messageHash TEXT,PRIMARY KEY(sourcePath,sourceId));
CREATE TABLE IF NOT EXISTS codex_rounds(conversationId TEXT PRIMARY KEY REFERENCES turns(id),ownerSessionId TEXT NOT NULL REFERENCES sessions(id),rootTurnId TEXT NOT NULL,startedAt TEXT,completedAt TEXT,executionStatus TEXT NOT NULL,captureStatus TEXT NOT NULL,eventSetHash TEXT NOT NULL,version INTEGER NOT NULL DEFAULT 1,snapshotHash TEXT,gaps TEXT NOT NULL,UNIQUE(ownerSessionId,rootTurnId));
CREATE TABLE IF NOT EXISTS codex_execution_map(nativeSessionId TEXT NOT NULL,nativeTurnId TEXT NOT NULL,conversationId TEXT NOT NULL REFERENCES turns(id),ownerSessionId TEXT NOT NULL REFERENCES sessions(id),status TEXT NOT NULL,startedAt TEXT,PRIMARY KEY(nativeSessionId,nativeTurnId));
CREATE TABLE IF NOT EXISTS codex_context_reservations(nativeSessionId TEXT NOT NULL,nativeTurnId TEXT NOT NULL,rootTurnId TEXT NOT NULL,conversationId TEXT NOT NULL REFERENCES turns(id),createdAt TEXT NOT NULL,PRIMARY KEY(nativeSessionId,nativeTurnId));
CREATE INDEX IF NOT EXISTS codex_event_round ON traces(conversationId);
CREATE INDEX IF NOT EXISTS codex_sources_session ON codex_source_meta(nativeSessionId);
CREATE INDEX IF NOT EXISTS codex_execution_root ON codex_execution_sources(rootTurnId);
CREATE INDEX IF NOT EXISTS codex_execution_identity ON codex_execution_sources(nativeSessionId,nativeTurnId);
CREATE INDEX IF NOT EXISTS codex_round_root ON codex_rounds(rootTurnId);
CREATE INDEX IF NOT EXISTS codex_map_conversation ON codex_execution_map(conversationId);
CREATE INDEX IF NOT EXISTS codex_event_root ON codex_event_meta(rootTurnId);
`);
        if (!store.rows('PRAGMA table_info(codex_event_sources)').some(row => row.name === 'messageHash')) store.db.exec('ALTER TABLE codex_event_sources ADD COLUMN messageHash TEXT');
        // Reconciliation probes these identities once per event. The sourcePath-first
        // primary key cannot serve sourceId lookups and caused quadratic full scans.
        store.db.exec(`CREATE INDEX IF NOT EXISTS codex_event_source_lookup ON codex_event_sources(sourceId,messageHash);
CREATE INDEX IF NOT EXISTS codex_event_execution_lookup ON codex_event_meta(originSessionId,nativeTurnId);`);
        // Legacy requests are not safe to resume until their raw sources have been reconciled.
        store.db.prepare(`UPDATE batches SET status='blocked',error='旧版 Codex 轨迹需原始记录回放修复'
WHERE uploaded=0 AND status='pending' AND sessionId IN (SELECT id FROM sessions WHERE agentType='codex-cli')
AND NOT EXISTS (SELECT 1 FROM codex_rounds r WHERE r.conversationId=batches.conversationId)`).run();
        this.pruneEmptySessions();
    }
    private transaction<T>(work: () => T): T {
        const own = !this.store.db.isTransaction;
        if (own) this.store.db.exec('BEGIN IMMEDIATE');
        try { const result = work(); if (own) this.store.db.exec('COMMIT'); return result; }
        catch (error) { if (own) this.store.db.exec('ROLLBACK'); throw error; }
    }
    private sources(nativeIds?: string[]): Source[] {
        const rows = nativeIds ? this.store.rows(`WITH RECURSIVE origins(id) AS (
            SELECT value FROM json_each(?) UNION SELECT m.parentNativeSessionId FROM codex_source_meta m
            JOIN origins o ON m.nativeSessionId=o.id WHERE m.parentNativeSessionId IS NOT NULL)
            SELECT * FROM codex_source_meta WHERE nativeSessionId IN origins`,JSON.stringify(nativeIds)) : this.store.rows('SELECT * FROM codex_source_meta');
        return rows.map(row => ({ ...row, gaps: JSON.parse(String(row.gaps)), parentNativeSessionId: row.parentNativeSessionId ?? undefined, agentPath: row.agentPath ?? undefined, startedAt: row.startedAt ?? undefined })) as unknown as Source[];
    }
    private metadata(nativeIds?: string[]): Map<string, Source> {
        const merged = new Map<string, Source>();
        for (const source of this.sources(nativeIds)) {
            const prior = merged.get(source.nativeSessionId);
            if (!prior) { merged.set(source.nativeSessionId, source); continue; }
            const conflicts = prior.sourceKind !== source.sourceKind ? ['source_kind_conflict'] : [];
            if (prior.parentNativeSessionId && source.parentNativeSessionId && prior.parentNativeSessionId !== source.parentNativeSessionId)
                conflicts.push('source_parent_conflict');
            merged.set(source.nativeSessionId, { ...prior, sourceKind: conflicts.length ? 'unknown' : prior.sourceKind, startedAt: minimum([prior.startedAt, source.startedAt]), gaps: [...new Set([...prior.gaps, ...source.gaps, ...conflicts, ...(resolve(prior.cwd) !== resolve(source.cwd) ? ['source_directory_conflict'] : [])])], parentNativeSessionId: prior.parentNativeSessionId ?? source.parentNativeSessionId, agentPath: prior.agentPath ?? source.agentPath });
        }
        return merged;
    }
    private executions(rootIds?: string[]): Execution[] {
        const merged = new Map<string, Execution>();
        // Include every mirror of the same execution, even when sources disagree about its root.
        const rows = rootIds ? this.store.rows(`SELECT * FROM codex_execution_sources WHERE (nativeSessionId,nativeTurnId) IN
            (SELECT nativeSessionId,nativeTurnId FROM codex_execution_sources WHERE rootTurnId IN (SELECT value FROM json_each(?))) ORDER BY sourcePath`,
            JSON.stringify(rootIds)) : this.store.rows('SELECT * FROM codex_execution_sources ORDER BY sourcePath');
        for (const row of rows) {
            const next = { ...row, parentTurnId: row.parentTurnId ?? undefined, startedAt: row.startedAt ?? undefined, completedAt: row.completedAt ?? undefined, expectedChildren: JSON.parse(String(row.expectedChildren)), gaps: JSON.parse(String(row.gaps)) } as unknown as Execution;
            const key = executionKey(next.nativeSessionId, next.nativeTurnId), prior = merged.get(key);
            if (!prior) { merged.set(key, next); continue; }
            const expected = new Map([...prior.expectedChildren, ...next.expectedChildren].map(child => [child.callId, child]));
            const status = next.completedAt && (!prior.completedAt || next.completedAt >= prior.completedAt) ? next.status : prior.status;
            merged.set(key, { ...prior, status, startedAt: minimum([prior.startedAt, next.startedAt]), completedAt: maximum([prior.completedAt, next.completedAt]), expectedChildren: [...expected.values()], gaps: [...new Set([...prior.gaps, ...next.gaps, ...(prior.rootTurnId !== next.rootTurnId ? ['root_identity_conflict'] : [])])] });
        }
        return [...merged.values()];
    }
    /** Prevent a mirror, history scan or an in-flight reader from restoring a deleted event. */
    filterExpired(snapshot: CodexSnapshot) {
        // Child rollouts have their own reader and native session identity.
        if (!this.store.row("SELECT 1 FROM expired_trace_sources WHERE agentType='codex-cli' AND nativeSessionId=? LIMIT 1", snapshot.nativeSessionId)) return false;
        for (const turn of snapshot.turns) {
            turn.records = turn.records.filter(record => {
                const origin = record.originSessionId || snapshot.nativeSessionId;
                if (!this.store.isExpiredSource('codex-cli', origin, `codex:v2:${JSON.stringify([origin, record.sourceId])}`,record.message.chat_time)) return true;
                if (record.message.role === 'user' && !turn.gaps.includes('expired_user')) turn.gaps.push('expired_user');
                return false;
            });
        }
        return true;
    }
    // Fetch references in rowid order, once per file. Never substitute another
    // event if a trace was replaced or its message was corrected after capture.
    restoreCheckpoint(path: string, body: string): CodexReaderState | undefined {
        const state = JSON.parse(body) as CodexReaderState;
        if (!state?.parser?.snapshot?.turns) return;
        const snapshot = state.parser.snapshot;
        const references: StoredRecord[] = [];
        for (const turn of snapshot.turns) for (const record of turn.records as StoredRecord[]) {
            if (record.messageHash !== undefined) references.push(record);
            else if (!record.message) return;
        }
        if (!references.length) return state;
        if (snapshot.sourcePath !== path) return;
        const ids = references.map(record => record.traceId);
        const rows = this.store.db.prepare('SELECT id,sourceId,message FROM traces WHERE id IN (SELECT value FROM json_each(?))');
        const messages = new Map<number, Row>();
        for (const row of rows.iterate(JSON.stringify(ids))) messages.set(Number(row.id), row);
        for (const record of references) {
            const row = messages.get(Number(record.traceId));
            if (!row || row.sourceId !== traceKey(snapshot, record) || messageDigest(String(row.message)) !== record.messageHash) return;
            record.message = JSON.parse(String(row.message));
            if (record.rawRef !== undefined) {
                const path = rawPaths[record.rawRef];
                if (!path) return;
                const parent = path.slice(0, -1).reduce((item, key) => object(item[key]), object(record.raw));
                const key = path.at(-1)!;
                if (parent[key] !== null) return;
                parent[key] = record.message.content;
                delete record.rawRef;
            }
            delete record.messageHash;
            delete record.traceId;
        }
        return state;
    }
    checkpoint(state: CodexReaderState): string | null {
        if (state.version !== codexReaderVersion) return null;
        const hasExpired = this.filterExpired(state.parser.snapshot);
        // Pending events have no stable turn identity yet. Re-read the file when
        // its next boundary arrives instead of persisting an unattributed body.
        if (hasExpired && state.parser.pending.length) return null;
        const { parser } = state, { snapshot } = parser;
        const cutoff = sourceCutoff();
        snapshot.turns = snapshot.turns.filter(turn=>turn.records.length || !turn.gaps.includes('expired_user')
            || turn.nativeTurnId===parser.activeTurnId || !turn.completedAt || turn.completedAt>=cutoff);
        if (!snapshot.turns.some(canReference)) return JSON.stringify(state);
        const stored = new Map<string, Row>();
        const rows = this.store.db.prepare(`SELECT id,sourceId,message FROM traces WHERE id IN (
            SELECT m.traceId FROM codex_event_sources s JOIN codex_event_meta m ON m.sourceId=s.sourceId
            WHERE s.sourcePath=?)`);
        for (const row of rows.iterate(snapshot.sourcePath)) stored.set(String(row.sourceId), row);
        const turns = snapshot.turns.map(turn => {
            if (!canReference(turn)) return turn;
            const records = turn.records.map(record => {
                const saved = stored.get(traceKey(snapshot, record));
                if (!saved || saved.message !== JSON.stringify(record.message)) return record;
                const { message: _message, ...rest } = record;
                return { ...rest, ...compactRaw(record.raw, record.message.content), traceId: saved.id, messageHash: messageDigest(saved.message) };
            });
            return {...turn, records};
        });
        return JSON.stringify({ ...state, parser: { ...parser, snapshot: { ...snapshot, turns } } });
    }
    expireTraces(ids: number[]) {
        const selected = JSON.stringify(ids);
        const events = 'SELECT * FROM codex_event_meta WHERE traceId IN (SELECT value FROM json_each(?))';
        if (!this.store.row(`SELECT 1 FROM (${events}) LIMIT 1`, selected)) return;
        if (this.store.row("SELECT 1 FROM sqlite_master WHERE name='codex_sources'")) {
            const sources = this.store.rows(`SELECT path FROM codex_sources WHERE state IS NOT NULL AND
                (nativeSessionId IN (SELECT originSessionId FROM (${events})) OR path IN
                (SELECT es.sourcePath FROM codex_event_sources es JOIN (${events}) m ON m.sourceId=es.sourceId))`, selected, selected);
            for (const source of sources) {
                let scrubbed: string | null = null;
                const cached = this.store.row('SELECT state,updatedAt FROM codex_sources WHERE path=?', String(source.path));
                try {
                    const state = restoreCodexReader(this.restoreCheckpoint(String(source.path), String(cached?.state)));
                    if (state) { rememberCodexPrefix(this.store,state); scrubbed = this.checkpoint(state); }
                }
                catch (error) { if (!(error instanceof SyntaxError || error instanceof TypeError)) throw error; }
                const updatedAt = new Date(Math.max(Date.now(), Date.parse(String(cached?.updatedAt)) + 1)).toISOString();
                this.store.db.prepare('UPDATE codex_sources SET state=?,updatedAt=? WHERE path=?').run(scrubbed, updatedAt, String(source.path));
            }
        }
        this.store.db.prepare(`UPDATE codex_execution_sources SET gaps=json_insert(gaps,'$[#]','expired_user')
            WHERE (nativeSessionId,nativeTurnId) IN (SELECT m.originSessionId,m.nativeTurnId FROM (${events}) m
            JOIN traces t ON t.id=m.traceId WHERE json_extract(t.message,'$.role')='user')
            AND NOT EXISTS(SELECT 1 FROM json_each(gaps) WHERE value='expired_user')`).run(selected);
        this.store.db.prepare(`DELETE FROM codex_event_sources WHERE sourceId IN (SELECT sourceId FROM (${events}))`).run(selected);
        this.store.db.prepare('DELETE FROM codex_event_meta WHERE traceId IN (SELECT value FROM json_each(?))').run(selected);
    }
    apply(snapshots: CodexSnapshot[], options: { prepareUploads?: boolean; requireBinding?: boolean; historical?: boolean; rootIds?: string[]; liveScopes?: ReadonlyMap<string, string> } = {}) {
        return this.transaction(() => {
            // A live replay can repair execution metadata, but cannot rewrite
            // historical traces outside the current installation's capture window.
            const liveStart = options.liveScopes?.size ? this.store.memory.captureStart('codex-cli') : undefined;
            const affected = new Set(options.rootIds ?? snapshots.flatMap(snapshot => snapshot.turns.map(turn => turn.rootTurnId)));
            for (const snapshot of snapshots) {
                if (!snapshot.sourcePath || !snapshot.nativeSessionId) continue;
                if (!options.rootIds) for (const row of this.store.rows('SELECT rootTurnId FROM codex_execution_sources WHERE sourcePath=?', snapshot.sourcePath)) affected.add(String(row.rootTurnId));
                if (!options.historical && !options.rootIds) omitCodexPrefix(this.store,snapshot);
                this.filterExpired(snapshot);
                if (options.rootIds) {
                    const roots = JSON.stringify(options.rootIds);
                    this.store.db.prepare('DELETE FROM codex_execution_sources WHERE sourcePath=? AND rootTurnId IN (SELECT value FROM json_each(?))').run(snapshot.sourcePath, roots);
                    this.store.db.prepare('DELETE FROM codex_event_sources WHERE sourcePath=? AND sourceId IN (SELECT sourceId FROM codex_event_meta WHERE rootTurnId IN (SELECT value FROM json_each(?)))').run(snapshot.sourcePath, roots);
                }
                if (!hasCodexActivity(snapshot)) {
                    if (options.rootIds) continue;
                    const prior = this.store.row('SELECT gaps FROM codex_source_meta WHERE sourcePath=?', snapshot.sourcePath);
                    if (prior && (this.store.row('SELECT 1 FROM codex_execution_sources WHERE sourcePath=? LIMIT 1', snapshot.sourcePath)
                        || this.store.row('SELECT 1 FROM codex_event_sources WHERE sourcePath=? LIMIT 1', snapshot.sourcePath))) {
                        this.store.db.prepare('UPDATE codex_source_meta SET gaps=? WHERE sourcePath=?').run(JSON.stringify([...new Set([...JSON.parse(String(prior.gaps)), 'source_became_empty'])]), snapshot.sourcePath);
                    }
                    continue;
                }
                if (!options.rootIds) {
                    this.store.db.prepare('DELETE FROM codex_execution_sources WHERE sourcePath=?').run(snapshot.sourcePath);
                    this.store.db.prepare('DELETE FROM codex_event_sources WHERE sourcePath=?').run(snapshot.sourcePath);
                }
                this.store.db.prepare(`INSERT INTO codex_source_meta VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(sourcePath) DO UPDATE SET nativeSessionId=excluded.nativeSessionId,cwd=excluded.cwd,parentNativeSessionId=excluded.parentNativeSessionId,agentPath=excluded.agentPath,sourceKind=excluded.sourceKind,startedAt=excluded.startedAt,gaps=excluded.gaps`).run(snapshot.sourcePath, snapshot.nativeSessionId, snapshot.cwd, snapshot.parentNativeSessionId ?? null, snapshot.agentPath ?? null, snapshot.sourceKind, snapshot.startedAt ?? null, JSON.stringify(snapshot.gaps));
                if (!['user', 'subagent'].includes(snapshot.sourceKind)) continue;
                const scopeId = options.historical ? undefined : options.liveScopes?.get(snapshot.sourcePath);
                for (const turn of snapshot.turns) {
                    if (turn.sourceKind === 'background' || turn.sourceKind === 'unknown') continue;
                    if (turn.displays && turn.status !== 'running') {
                        const counts = { L1: 0, L2: 0, L3: 0 };
                        for (const display of turn.displays) counts[display.level]++;
                        const note = JSON.stringify({ agentType: 'codex-cli', version: codexReaderVersion,
                            sessionId: snapshot.nativeSessionId, turnId: turn.nativeTurnId, ...counts });
                        if (!this.store.row('SELECT 1 FROM diagnostics WHERE message=?', note)) this.store.diagnostic(note);
                    }
                    this.store.db.prepare('INSERT INTO codex_execution_sources VALUES(?,?,?,?,?,?,?,?,?,?)').run(snapshot.sourcePath, snapshot.nativeSessionId, turn.nativeTurnId, turn.rootTurnId, turn.parentTurnId ?? null, turn.startedAt ?? null, turn.completedAt ?? null, turn.status, JSON.stringify(turn.expectedChildren), JSON.stringify(turn.gaps));
                    for (const record of filterBindRecords(turn.records)) {
                        const sourceId = JSON.stringify([record.originSessionId || snapshot.nativeSessionId, record.sourceId]);
                        if (!sourceId || !record.message) continue;
                        const normalized = isTraceControl(record) ? record : normalizeTaskTrace('codex-cli', record);
                        if (!normalized?.message || !isTraceControl(normalized) && !hasTaskContent(normalized.message)) continue;
                        if (Array.isArray((record.raw as Record<string, unknown>).bindCallIds)) normalized.raw = { ...(normalized.raw as Record<string, unknown>), bindCallIds: (record.raw as Record<string, unknown>).bindCallIds };
                        let meta = this.store.row('SELECT traceId FROM codex_event_meta WHERE sourceId=source_key(?)', sourceId);
                        const time = isoTime(record.message.chat_time);
                        const isLive = scopeId && liveStart && (!time || time >= liveStart);
                        if (!meta) {
                            const inserted = this.store.db.prepare('INSERT INTO traces(sessionId,conversationId,sourceId,raw,message,createdAt,isLive) VALUES(NULL,NULL,?,?,?,?,?)').run(this.store.sourceKey(`codex:v2:${sourceId}`), encodeTraceRaw(normalized.raw, normalized.message), JSON.stringify(normalized.message), now(), isLive ? 1 : 0);
                            meta = { traceId: Number(inserted.lastInsertRowid) };
                        } else if ((!scopeId || isLive)
                            && (isTraceControl(record) || hasTaskContent(record.message))
                            && (!(isTraceControl(record) || Array.isArray((record.raw as Record<string, unknown>).bindCallIds)) || !this.bindingAuditFrozen(Number(meta.traceId)))) {
                            const raw = encodeTraceRaw(normalized.raw, normalized.message), message = JSON.stringify(normalized.message);
                            this.store.db.prepare('UPDATE traces SET raw=?,message=? WHERE id=? AND (raw<>? OR message<>?)').run(raw, message, Number(meta.traceId), raw, message);
                        }
                        this.store.db.prepare(`INSERT INTO codex_event_meta(sourceId,traceId,originSessionId,nativeTurnId,rootTurnId,sourceOrdinal,agentPath) VALUES(?,?,?,?,?,?,?) ON CONFLICT(sourceId) DO UPDATE SET originSessionId=excluded.originSessionId,nativeTurnId=excluded.nativeTurnId,rootTurnId=excluded.rootTurnId,sourceOrdinal=excluded.sourceOrdinal,agentPath=excluded.agentPath`).run(this.store.sourceKey(sourceId), Number(meta.traceId), record.originSessionId || snapshot.nativeSessionId, record.nativeTurnId ?? turn.nativeTurnId, turn.rootTurnId, record.sourceOrdinal, record.agentPath ?? snapshot.agentPath ?? null);
                        this.store.db.prepare('INSERT OR REPLACE INTO codex_event_sources(sourcePath,sourceId,messageHash) VALUES(?,?,?)').run(snapshot.sourcePath, this.store.sourceKey(sourceId), hash(record.message));
                    }
                }
            }
            const roots = [...affected];
            if (roots.length) this.reconcile(options.requireBinding, roots, !!options.historical);
            if (!options.historical) this.pruneEmptySessions(snapshots.map(snapshot => snapshot.nativeSessionId));
            if (options.prepareUploads) this.prepareUploads(options.requireBinding, roots);
            return { rounds: Number(this.store.row('SELECT count(*) AS n FROM codex_rounds')?.n ?? 0), rootIds: roots };
        });
    }
    private bindingAuditFrozen(traceId: number): boolean {
        if (this.store.row('SELECT 1 FROM traces t JOIN batches b ON b.id=t.batchId WHERE t.id=? AND (b.attempts>0 OR b.uploaded=1)', traceId)) return true;
        return !!this.store.row("SELECT 1 FROM sqlite_master WHERE name='batch_traces'")
            && !!this.store.row('SELECT 1 FROM batch_traces bt JOIN batches b ON b.id=bt.batchId WHERE bt.traceId=? AND (b.attempts>0 OR b.uploaded=1)', traceId);
    }
    /** Remove only proven initialization-only sources, never unresolved or audit-bearing work. */
    pruneEmptySessions(nativeIds?: string[]) {
        return this.transaction(() => {
            const tables = new Set(this.store.rows("SELECT name FROM sqlite_master WHERE type='table'").map(row => String(row.name)));
            let removed = 0;
            for (const source of this.metadata(nativeIds).values()) {
                if (source.sourceKind !== 'user' || source.gaps.length || source.parentNativeSessionId) continue;
                const nativeId = source.nativeSessionId;
                if (this.store.row('SELECT 1 FROM codex_execution_sources WHERE nativeSessionId=? LIMIT 1', nativeId)
                    || this.store.row('SELECT 1 FROM codex_event_meta WHERE originSessionId=? LIMIT 1', nativeId)
                    || this.store.row('SELECT 1 FROM codex_context_reservations WHERE nativeSessionId=? LIMIT 1', nativeId)
                    || this.store.row('SELECT 1 FROM codex_execution_map WHERE nativeSessionId=? LIMIT 1', nativeId)
                    || this.store.row('SELECT 1 FROM codex_source_meta WHERE parentNativeSessionId=? LIMIT 1', nativeId)
                    || this.store.row("SELECT 1 FROM sessions WHERE agentType='codex-cli' AND parentNativeSessionId=? LIMIT 1", nativeId)
                    || this.store.row('SELECT 1 FROM codex_event_sources e JOIN codex_source_meta s ON s.sourcePath=e.sourcePath WHERE s.nativeSessionId=? LIMIT 1', nativeId)) continue;
                if (tables.has('codex_receipts') && this.store.row("SELECT 1 FROM codex_receipts WHERE json_valid(event) AND json_extract(event,'$.nativeSessionId')=? AND COALESCE(json_extract(event,'$.nativeTurnId'),'')<>'' AND json_extract(event,'$.event')<>'session-start' LIMIT 1", nativeId)) continue;
                if (tables.has('codex_sources')) {
                    let unsafe = false;
                    for (const reader of this.store.rows('SELECT state,error FROM codex_sources WHERE nativeSessionId=? OR path IN(SELECT sourcePath FROM codex_source_meta WHERE nativeSessionId=?)', nativeId, nativeId)) {
                        if (reader.error) { unsafe = true; break; }
                        if (reader.state == null) continue;
                        try {
                            const state = JSON.parse(String(reader.state));
                            if (!state?.parser?.snapshot || state.parser.pending?.length || hasCodexActivity(state.parser.snapshot)) unsafe = true;
                        } catch { unsafe = true; }
                    }
                    if (unsafe) continue;
                }
                const session = this.store.row("SELECT * FROM sessions WHERE agentType='codex-cli' AND nativeSessionId=?", nativeId);
                if (session) {
                    const id = String(session.id), taskId = String(session.taskId);
                    if (session.currentTurnId || session.parentNativeSessionId || session.overview
                        || this.store.row('SELECT 1 FROM turns WHERE sessionId=? LIMIT 1', id)
                        || this.store.row('SELECT 1 FROM traces WHERE sessionId=? LIMIT 1', id)
                        || this.store.row('SELECT 1 FROM batches WHERE sessionId=? LIMIT 1', id)
                        || this.store.row('SELECT 1 FROM codex_rounds WHERE ownerSessionId=? LIMIT 1', id)
                        || this.store.row('SELECT 1 FROM codex_execution_map WHERE ownerSessionId=? LIMIT 1', id)
                        || this.store.row("SELECT 1 FROM recalls WHERE sessionId=? AND (kind<>'initial' OR conversationId IS NOT NULL OR query IS NOT NULL OR data IS NOT NULL AND data<>'null' OR COALESCE(content,'')<>'') LIMIT 1", id)
                        || this.store.row('SELECT 1 FROM bindings WHERE objectId IN(?,?) OR (objectId=? AND NOT EXISTS(SELECT 1 FROM projects WHERE id=?)) LIMIT 1', id, taskId, String(session.objectId), String(session.objectId))) continue;
                    this.store.db.prepare('DELETE FROM recalls WHERE sessionId=?').run(id);
                    this.store.db.prepare('DELETE FROM sessions WHERE id=?').run(id);
                    this.store.db.prepare('DELETE FROM tasks WHERE id=? AND NOT EXISTS(SELECT 1 FROM sessions WHERE taskId=?) AND NOT EXISTS(SELECT 1 FROM bindings WHERE objectId=?) AND NOT EXISTS(SELECT 1 FROM batches WHERE objectId=?)').run(taskId, taskId, taskId, taskId);
                    removed++;
                }
                if (tables.has('codex_sources')) this.store.db.prepare('DELETE FROM codex_sources WHERE nativeSessionId=? OR path IN(SELECT sourcePath FROM codex_source_meta WHERE nativeSessionId=?)').run(nativeId, nativeId);
                if (tables.has('codex_receipts')) this.store.db.prepare("DELETE FROM codex_receipts WHERE json_valid(event) AND json_extract(event,'$.nativeSessionId')=?").run(nativeId);
                this.store.db.prepare('DELETE FROM codex_source_meta WHERE nativeSessionId=?').run(nativeId);
            }
            return removed;
        });
    }
    private reconcile(requireBinding = false, rootIds?: string[], historical = false): void {
        if (rootIds) {
            // Include both roots of conflicting mirrors without falling back to every execution.
            const related = new Set(rootIds);
            for (;;) {
                const rows = this.store.rows(`SELECT DISTINCT rootTurnId FROM codex_execution_sources WHERE (nativeSessionId,nativeTurnId) IN
                    (SELECT nativeSessionId,nativeTurnId FROM codex_execution_sources WHERE rootTurnId IN (SELECT value FROM json_each(?)))`, JSON.stringify([...related]));
                const before = related.size;
                for (const row of rows) related.add(String(row.rootTurnId));
                if (related.size === before) break;
            }
            rootIds.splice(0, rootIds.length, ...related);
        }
        const executions = this.executions(rootIds);
        const nativeIds = rootIds ? [...new Set(executions.map(item=>item.nativeSessionId))] : undefined;
        const metadata = this.metadata(nativeIds);
        const roots = rootIds ? [JSON.stringify(rootIds)] : [];
        const rootFilter = rootIds ? ' AND rootTurnId IN (SELECT value FROM json_each(?))' : '';
        const sessions = rootIds ? this.store.rows("SELECT * FROM sessions WHERE agentType='codex-cli' AND nativeSessionId IN (SELECT value FROM json_each(?))", JSON.stringify([...metadata.keys()]))
            : this.store.rows("SELECT * FROM sessions WHERE agentType='codex-cli'");
        const local = new Map<string, Session>();
        const frozen = new Set(sessions.filter(row => {
            const scope = this.store.memory.get(String(row.objectId)); return !scope && requireBinding ? !this.store.memory.configured('codex-cli') : !!scope && !this.store.memory.configured(scope.agentType);
        }).map(row => String(row.id)));
        const frozenIds = [...frozen], placeholders = frozenIds.map(() => '?').join(',') || "''";
        // Establish main identities first. Child execution directories never change root project routing.
        for (const source of metadata.values()) if (source.sourceKind === 'user' && isAbsolute(source.cwd)) {
            const cwd = resolve(source.cwd);
            let session = this.store.row("SELECT * FROM sessions WHERE agentType='codex-cli' AND nativeSessionId=?", source.nativeSessionId) as unknown as Session | undefined;
            if (requireBinding && !session && !this.store.memory.local('codex-cli', cwd, false, source.nativeSessionId)) continue;
            if (!session && !source.gaps.length && !executions.some(execution => execution.nativeSessionId === source.nativeSessionId)
                && !this.store.row('SELECT 1 FROM codex_event_meta WHERE originSessionId=? LIMIT 1', source.nativeSessionId)
                && !this.store.row('SELECT 1 FROM codex_context_reservations WHERE nativeSessionId=? LIMIT 1', source.nativeSessionId)) continue;
            if (session && frozen.has(session.id)) { local.set(source.nativeSessionId, session); continue; }
            const conflict = source.gaps.includes('source_directory_conflict') ? '多个原始轨迹的目录不一致' : undefined;
            if (conflict) {
                const message = `Codex 会话目录冲突，保留原归属: ${source.nativeSessionId} (${conflict})`;
                if (!this.store.row('SELECT id FROM diagnostics WHERE message=?', message)) this.store.diagnostic(message);
                if (!source.gaps.includes('source_directory_conflict')) source.gaps.push('project_directory_conflict');
            } else {
                session = this.store.registerSession({ agentType: 'codex-cli', nativeSessionId: source.nativeSessionId, cwd });
                if (!source.gaps.length && session.cwd !== cwd) {
                    // Correct local identity only; tasks, spaces and upload scopes retain their IDs.
                    this.store.db.prepare('UPDATE sessions SET cwd=? WHERE id=?').run(cwd, session.id);
                    this.store.db.prepare('UPDATE tasks SET name=? WHERE id=? AND projectId IS NULL').run(basename(cwd) || '独立任务', session.taskId);
                    session = this.store.session(session.id)!;
                }
            }
            if (session) local.set(source.nativeSessionId, session);
        }
        const owner = (nativeSessionId: string, rootTurnId: string): Session | undefined => {
            let current: string | undefined = nativeSessionId;
            const visited = new Set<string>();
            while (current && !visited.has(current)) {
                visited.add(current);
                const source = metadata.get(current);
                if (source?.sourceKind === 'user') return local.get(current);
                if (!source) break;
                if (source.sourceKind !== 'subagent') return undefined;
                current = source.parentNativeSessionId;
            }
            // A broken or cyclic explicit parent chain cannot be replaced by a matching root ID.
            if (current) return undefined;
            // Some child metadata only has an explicit root turn; resolve it only when unique.
            const candidates = executions.filter(execution => execution.nativeTurnId === rootTurnId && metadata.get(execution.nativeSessionId)?.sourceKind === 'user');
            return candidates.length === 1 ? local.get(candidates[0]!.nativeSessionId) : undefined;
        };
        const userRoots = new Set(executions.filter(execution => metadata.get(execution.nativeSessionId)?.sourceKind === 'user' && (execution.gaps.includes('binding_boundary') || execution.gaps.includes('expired_user') || this.store.row(`SELECT m.sourceId FROM codex_event_meta m JOIN traces t ON t.id=m.traceId WHERE m.originSessionId=? AND m.nativeTurnId=? AND json_extract(t.message,'$.role')='user' AND EXISTS(SELECT 1 FROM codex_event_sources es WHERE es.sourceId=m.sourceId) LIMIT 1`, execution.nativeSessionId, execution.nativeTurnId))).map(execution => executionKey(execution.nativeSessionId, execution.rootTurnId)));
        const groups = new Map<string, Execution[]>();
        const affectedRounds = rootIds ? ' AND conversationId IN (SELECT conversationId FROM codex_rounds WHERE rootTurnId IN (SELECT value FROM json_each(?)))' : '';
        this.store.db.prepare(`DELETE FROM codex_execution_map WHERE ownerSessionId NOT IN (${placeholders})${affectedRounds}`).run(...frozenIds,...roots);
        for (const execution of executions) {
            const rootOwner = owner(execution.nativeSessionId, execution.rootTurnId);
            if (!rootOwner || frozen.has(rootOwner.id) || !userRoots.has(executionKey(rootOwner.nativeSessionId, execution.rootTurnId))) continue;
            const source = metadata.get(execution.nativeSessionId)!;
            if (source.sourceKind === 'subagent' && !local.has(execution.nativeSessionId)) {
                const child = this.store.registerSession({ agentType: 'codex-cli', nativeSessionId: source.nativeSessionId, cwd: rootOwner.cwd, parentNativeSessionId: source.parentNativeSessionId });
                const parentTask = this.store.row('SELECT projectId FROM tasks WHERE id=?', rootOwner.taskId);
                this.store.db.prepare('UPDATE tasks SET projectId=?,objectId=? WHERE id=?').run(parentTask?.projectId == null ? null : String(parentTask.projectId), rootOwner.objectId, child.taskId);
                this.store.db.prepare('UPDATE sessions SET objectId=?,parentNativeSessionId=? WHERE id=?').run(rootOwner.objectId, source.parentNativeSessionId ?? null, child.id);
                local.set(execution.nativeSessionId, this.store.session(child.id)!);
            }
            const turn = this.store.startTurn(rootOwner.id, execution.rootTurnId, false);
            execution.ownerSessionId = rootOwner.id; execution.conversationId = turn.id; execution.agentPath = source.agentPath;
            this.store.db.prepare('INSERT INTO codex_execution_map VALUES(?,?,?,?,?,?)').run(execution.nativeSessionId, execution.nativeTurnId, turn.id, rootOwner.id, execution.status, execution.startedAt ?? null);
            const group = groups.get(turn.id) ?? []; group.push(execution); groups.set(turn.id, group);
        }
        this.store.db.prepare(`UPDATE codex_rounds SET captureStatus='incomplete',gaps='["source_replaced_or_unresolved"]' WHERE ownerSessionId NOT IN (${placeholders}) AND conversationId NOT IN(SELECT conversationId FROM codex_execution_map)${rootFilter}`).run(...frozenIds,...roots);
        this.store.db.prepare(`UPDATE traces SET sessionId=NULL,conversationId=NULL WHERE (sessionId IS NULL OR sessionId NOT IN (${placeholders})) AND id IN (SELECT traceId FROM codex_event_meta WHERE 1${rootFilter})`).run(...frozenIds,...roots);
        for (const [conversationId, group] of groups) {
            const ownerSessionId = group[0]!.ownerSessionId!;
            for (const execution of group) this.store.db.prepare(`UPDATE traces SET sessionId=?,conversationId=? WHERE id IN (SELECT m.traceId FROM codex_event_meta m WHERE m.originSessionId=? AND m.nativeTurnId=? AND EXISTS(SELECT 1 FROM codex_event_sources s WHERE s.sourceId=m.sourceId))`).run(ownerSessionId, conversationId, execution.nativeSessionId, execution.nativeTurnId);
            const rootSession = this.store.session(ownerSessionId)!;
            const rootExecutions = group.filter(execution => execution.nativeSessionId === rootSession.nativeSessionId);
            // Never synthesize a parent user task from a child-only transcript.
            const records = this.roundRecords(conversationId), hasUser = records.some(row => row.originSessionId === rootSession.nativeSessionId && row.message.role === 'user');
            const root = rootExecutions.find(execution => execution.nativeTurnId === execution.rootTurnId) ?? rootExecutions[0];
            const startedAt = minimum([root?.startedAt, ...records.filter(row => row.originSessionId === rootSession.nativeSessionId && row.message.role === 'user').map(row => row.message.chat_time)]);
            const completedAt = maximum(group.map(execution => execution.completedAt));
            const gaps = new Set<string>();
            for (const execution of group) {
                for (const gap of execution.gaps) if (gap !== 'expired_user') gaps.add(gap);
                for (const gap of metadata.get(execution.nativeSessionId)?.gaps ?? []) gaps.add(gap);
            }
            if (!root || (!hasUser && !root.gaps.includes('expired_user'))) gaps.add('root_user_input_missing');
            for (const row of records) if (Number(this.store.row('SELECT count(DISTINCT messageHash) AS n FROM codex_event_sources WHERE sourceId=source_key(?)', String(row.sourceId))?.n ?? 0) > 1) gaps.add('source_content_conflict');
            const missing: string[] = [];
            for (const execution of group) for (const expected of execution.expectedChildren) {
                if (expected.status === 'failed') continue;
                if (!group.some(child => child.nativeSessionId !== execution.nativeSessionId && matchesCodexChild(expected, child, child.startedAt)))
                    missing.push(expected.callId);
            }
            const ordered = orderTraceRecords(records, this.dependencyEdges(records, group));
            if (ordered.cyclic) gaps.add('source_order_conflict');
            const rootRunning = rootExecutions.some(execution => !terminal(execution.status));
            const childrenRunning = group.some(execution => execution.nativeSessionId !== rootSession.nativeSessionId && !terminal(execution.status));
            // Retention removes the entire turn; validated history can still replay its original sources.
            if (!rootRunning && !root?.gaps.includes('expired_user') && rootExecutions.every(execution=>execution.status==='completed')
                && !records.some(row=>row.originSessionId===rootSession.nativeSessionId && isAnswer(row.message)))
                gaps.add('root_assistant_missing');
            const captureStatus = gaps.size ? 'incomplete' : missing.length || childrenRunning ? 'awaiting_children' : rootRunning ? 'collecting' : 'complete';
            const executionStatus = rootRunning ? 'running' : rootExecutions.some(execution => execution.status === 'failed') ? 'failed' : rootExecutions.some(execution => execution.status === 'interrupted') ? 'interrupted' : rootExecutions.some(execution => execution.status === 'cancelled') ? 'cancelled' : 'completed';
            const fingerprint = hash(ordered.records.map(row => [row.sourceId, row.message, row.originSessionId, row.nativeTurnId]));
            const prior = this.store.row('SELECT * FROM codex_rounds WHERE conversationId=?', conversationId);
            this.store.db.prepare(`INSERT INTO codex_rounds(conversationId,ownerSessionId,rootTurnId,startedAt,completedAt,executionStatus,captureStatus,eventSetHash,version,gaps) VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(conversationId) DO UPDATE SET startedAt=excluded.startedAt,completedAt=excluded.completedAt,executionStatus=excluded.executionStatus,captureStatus=excluded.captureStatus,eventSetHash=excluded.eventSetHash,version=excluded.version,gaps=excluded.gaps`).run(conversationId, ownerSessionId, group[0]!.rootTurnId, startedAt ?? null, completedAt ?? null, executionStatus, captureStatus, fingerprint, prior ? Number(prior.version) + Number(prior.eventSetHash !== fingerprint) : 1, JSON.stringify([...gaps, ...missing.map(id => `missing_child:${id}`)]));
            this.store.db.prepare('UPDATE turns SET createdAt=COALESCE(?,createdAt),completedAt=? WHERE id=?').run(startedAt ?? null, captureStatus === 'complete' ? completedAt ?? now() : null, conversationId);
        }
        // Historical imports may overlap a live conversation. They never advance its current turn.
        if (historical) return;
        const nativeFilter = rootIds ? ' AND nativeSessionId IN (SELECT value FROM json_each(?))' : '';
        this.store.db.prepare(`DELETE FROM codex_context_reservations WHERE EXISTS(SELECT 1 FROM codex_execution_map m WHERE m.nativeSessionId=codex_context_reservations.nativeSessionId AND m.nativeTurnId=codex_context_reservations.nativeTurnId AND m.ownerSessionId NOT IN (${placeholders}))${nativeFilter}`).run(...frozenIds, ...(rootIds ? [JSON.stringify([...metadata.keys()])] : []));
        // The source parser, not a historical hook arrival, selects the most recent active context.
        for (const [nativeId, session] of local) {
            if (frozen.has(session.id)) continue;
            const latest = this.store.row('SELECT conversationId FROM codex_execution_map WHERE nativeSessionId=? ORDER BY startedAt DESC,rowid DESC LIMIT 1', nativeId);
            const reservation = this.store.row('SELECT conversationId FROM codex_context_reservations WHERE nativeSessionId=? ORDER BY createdAt DESC,rowid DESC LIMIT 1', nativeId);
            if (reservation || latest) this.store.db.prepare('UPDATE sessions SET currentTurnId=? WHERE id=?').run(reservation ? String(reservation.conversationId) : String(latest!.conversationId), session.id);
        }
        if (!rootIds) this.store.db.prepare(`UPDATE batches SET status='blocked',error='旧版 Codex 轨迹需原始记录回放修复' WHERE uploaded=0 AND status='pending' AND sessionId IN(SELECT id FROM sessions WHERE agentType='codex-cli') AND sessionId NOT IN (${placeholders}) AND NOT EXISTS(SELECT 1 FROM codex_rounds r WHERE r.conversationId=batches.conversationId)`).run(...frozenIds);
    }
    private callRecord(records: TraceRow[], execution: Execution, callId: string) {
        return records.find(row => row.originSessionId === execution.nativeSessionId && row.nativeTurnId === execution.nativeTurnId && ((row.message as { tool_calls?: { id?: string }[] }).tool_calls ?? []).some(call => call.id === callId));
    }
    roundRecords(conversationId: string): TraceRow[] {
        return this.store.rows(`SELECT t.*,m.sourceId AS canonicalSourceId,m.originSessionId,m.nativeTurnId,m.rootTurnId,m.sourceOrdinal,m.agentPath FROM traces t JOIN codex_event_meta m ON m.traceId=t.id LEFT JOIN internal_id_values identity ON identity.kind='source' AND identity.key=m.sourceId WHERE t.conversationId=? AND EXISTS(SELECT 1 FROM codex_event_sources s WHERE s.sourceId=m.sourceId) ORDER BY json_extract(t.message,'$.chat_time') ASC NULLS LAST,m.originSessionId,m.sourceOrdinal,coalesce(identity.originalValue,m.sourceId)`, conversationId).map(row => ({ ...row, sourceId: row.canonicalSourceId, ...readTrace(row) }));
    }
    private dependencyEdges(records: TraceRow[], executions: Execution[]): [string, string][] {
        const edges: [string, string][] = [];
        for (const execution of executions) for (const expected of execution.expectedChildren) {
            if (expected.status === 'failed') continue;
            const call = this.callRecord(records, execution, expected.callId);
            if (!call) continue;
            const dispatchedAt = expected.dispatchedAt ?? call.message.chat_time;
            const candidates = records.filter(row => (expected.agentId ? row.originSessionId === expected.agentId : expected.agentPath && row.agentPath === expected.agentPath)
                && (expected.kind !== 'followup' || (dispatchedAt && row.message.chat_time && row.message.chat_time >= dispatchedAt)));
            const first = orderTraceRecords(candidates).records[0];
            if (first) edges.push([String(call.sourceId), String(first.sourceId)]);
        }
        return edges;
    }
    orderedRoundRecords(conversationId: string, native?: TraceRow[]): TraceRow[] {
        const records = native ? native.sort((a,b) => String(a.message.chat_time).localeCompare(String(b.message.chat_time))
            || String(a.originSessionId).localeCompare(String(b.originSessionId)) || Number(a.sourceOrdinal)-Number(b.sourceOrdinal)
            || String(a.sourceId).localeCompare(String(b.sourceId))) : this.roundRecords(conversationId);
        const rootIds = [...new Set(records.map(record=>String(record.rootTurnId)))];
        return orderTraceRecords(records, this.dependencyEdges(records, this.executions(rootIds))).records;
    }
    prepareUploads(requireBinding = false, rootIds?: string[], repaired?: ReadonlySet<string>) {
        this.transaction(() => {
            const rounds = rootIds ? this.store.rows('SELECT * FROM codex_rounds WHERE rootTurnId IN (SELECT value FROM json_each(?)) ORDER BY startedAt,ownerSessionId,conversationId', JSON.stringify(rootIds))
                : this.store.rows('SELECT * FROM codex_rounds ORDER BY startedAt,ownerSessionId,conversationId');
            for (const round of rounds) {
                const owner = this.store.session(String(round.ownerSessionId),String(round.conversationId));
                if (!owner) {
                    this.store.uploads.report('session_missing',{sessionId:String(round.ownerSessionId),turnId:String(round.conversationId),agentType:'codex-cli'});
                    continue;
                }
                const id = String(round.conversationId), existing = this.store.batchForTurn(id);
                // A later pending-queue scan must not turn pre-installation history into a live upload.
                if (!existing && requireBinding && typeof round.completedAt === 'string'
                    && round.completedAt < (this.store.memory.captureStart('codex-cli') ?? '')) continue;
                // Repairing historical evidence cannot grant a new upload.
                if (repaired?.has(String(round.rootTurnId)) && (existing?.status !== 'blocked'
                    || existing.error !== incompleteRound || !existing.spaceIds?.length)) continue;
                if (existing && existing.objectId !== owner.objectId) {
                    this.store.uploads.report('session_project_mismatch',{sessionId:owner.id,turnId:id,batchId:existing.id,scopeId:existing.objectId});
                    continue;
                }
                if (existing?.status === 'expired') continue;
                if (existing?.attempts || existing?.uploaded) {
                    if (!round.snapshotHash) {
                        const messages = this.store.uploadTraces(String(round.ownerSessionId), this.orderedRoundRecords(id)).map(row => row.message);
                        const originalHash = JSON.stringify(existing.messages) === JSON.stringify(messages) ? String(round.eventSetHash) : `legacy:${hash(existing.messages)}`;
                        this.store.db.prepare('UPDATE codex_rounds SET snapshotHash=? WHERE conversationId=?').run(originalHash, id);
                    }
                    continue;
                }
                if (round.captureStatus !== 'complete' || round.executionStatus !== 'completed') {
                    if (existing) this.store.updateBatch(existing.id, { status: 'blocked', error: incompleteRound });
                    continue;
                }
                if (existing && round.snapshotHash === round.eventSetHash && (['pending', 'deferred', 'local_only', 'cancelled'].includes(existing.status) || existing.error === '整轮轨迹超出保守上传容量；完整内容已保留')) continue;
                const rows = this.store.uploadTraces(String(round.ownerSessionId), this.orderedRoundRecords(id));
                if (!rows.length && !existing) continue;
                const batchId = existing?.id ?? randomUUID(), session = owner;
                const targets = existing?.spaceIds ?? this.store.uploads.live(session,id);
                if (!targets.length && (requireBinding || this.store.admitsSnapshot)) continue;
                const snapshot = this.store.liveSnapshot(rows, session.objectId, existing?.id, targets);
                if (existing) this.store.db.prepare('UPDATE batches SET messages=?,messageTraceIds=?,status=?,error=?,spaceIds=? WHERE id=? AND attempts=0 AND uploaded=0').run(snapshot.payload, snapshot.messageTraceIds, snapshot.status, snapshot.error, snapshot.targets, batchId);
                else this.store.db.prepare('INSERT INTO batches(id,sessionId,objectId,conversationId,messages,messageTraceIds,status,error,spaceIds,createdAt) VALUES(?,?,?,?,?,?,?,?,?,?)').run(batchId, session.id, session.objectId, id, snapshot.payload, snapshot.messageTraceIds, snapshot.status, snapshot.error, snapshot.targets, typeof round.startedAt === 'string' ? round.startedAt : now());
                this.store.db.prepare('UPDATE traces SET batchId=? WHERE conversationId=? AND id IN (SELECT traceId FROM codex_event_meta)').run(batchId, id);
                this.store.db.prepare('UPDATE codex_rounds SET snapshotHash=? WHERE conversationId=?').run(String(round.eventSetHash), id);
            }
        });
    }
    reserveContext(nativeSessionId: string, nativeTurnId: string, rootTurnId = nativeTurnId, source?: CodexSnapshot) {
        if (!nativeTurnId || !rootTurnId) return undefined;
        const metadata = this.metadata().get(nativeSessionId) ?? (source?.nativeSessionId === nativeSessionId ? source : undefined);
        if (metadata?.sourceKind !== 'user' || !isAbsolute(metadata.cwd)) return undefined;
        return this.transaction(() => {
            const known = this.context(nativeSessionId, nativeTurnId);
            if (known) return known;
            // A real prompt may arrive before its rollout turn. Reserve that task
            // explicitly; initialization-only source discovery never registers it.
            const session = this.store.registerSession({ agentType: 'codex-cli', nativeSessionId, cwd: metadata.cwd });
            const turn = this.store.startTurn(session.id, rootTurnId, false);
            this.store.db.prepare('DELETE FROM codex_context_reservations WHERE nativeSessionId=?').run(nativeSessionId);
            this.store.db.prepare('INSERT INTO codex_context_reservations VALUES(?,?,?,?,?)').run(nativeSessionId, nativeTurnId, rootTurnId, turn.id, now());
            this.store.db.prepare('UPDATE sessions SET currentTurnId=? WHERE id=?').run(turn.id, session.id);
            return { sessionId: session.id, conversationId: turn.id };
        });
    }
    context(nativeSessionId: string, nativeTurnId?: string) {
        const session = this.store.row("SELECT id,currentTurnId FROM sessions WHERE agentType='codex-cli' AND nativeSessionId=?", nativeSessionId);
        if (!session) return undefined;
        const mapped = nativeTurnId ? this.store.row('SELECT conversationId FROM codex_execution_map WHERE nativeSessionId=? AND nativeTurnId=? UNION ALL SELECT conversationId FROM codex_context_reservations WHERE nativeSessionId=? AND nativeTurnId=? LIMIT 1', nativeSessionId, nativeTurnId, nativeSessionId, nativeTurnId) : undefined;
        const conversationId = mapped?.conversationId ?? (!nativeTurnId ? session.currentTurnId : undefined);
        return conversationId ? { sessionId: String(session.id), conversationId: String(conversationId) } : undefined;
    }
    hasSession(id: string) { return !!this.store.row("SELECT m.nativeSessionId FROM codex_source_meta m JOIN sessions s ON s.nativeSessionId=m.nativeSessionId AND s.agentType='codex-cli' WHERE s.id=? LIMIT 1", id); }
    decorateSessions(sessions: Row[]): Row[] {
        const meta = this.metadata(sessions.filter(session => session.agentType === 'codex-cli').map(session => String(session.nativeSessionId)));
        const visible = sessions.filter(session => session.agentType !== 'codex-cli' || meta.get(String(session.nativeSessionId))?.sourceKind === 'user');
        const projects = new Map(this.store.rows('SELECT id,projectId FROM tasks WHERE id IN (SELECT value FROM json_each(?))',
            JSON.stringify(visible.map(session => session.taskId))).map(task => [String(task.id), task.projectId]));
        // Lists need eligible round counts and clocks, not the detail view's event ordering.
        const stats = new Map(this.store.rows(`SELECT r.ownerSessionId,count(*) AS turnCount,
            min(nullif(r.startedAt,'')) AS startedAt,max(nullif(r.startedAt,'')) AS lastStartedAt,max(nullif(r.completedAt,'')) AS completedAt
            FROM codex_rounds r WHERE r.ownerSessionId IN (SELECT value FROM json_each(?))
            AND EXISTS(SELECT 1 FROM traces t JOIN codex_event_meta m ON m.traceId=t.id JOIN codex_event_sources es ON es.sourceId=m.sourceId
                WHERE t.conversationId=r.conversationId AND NOT(json_extract(t.message,'$.role')='system'
                    AND coalesce(json_extract(t.raw,'$.type'),'') IN ('memos-bind-operation','memos-skill-read')))
            GROUP BY r.ownerSessionId`, JSON.stringify(visible.filter(session => session.agentType === 'codex-cli').map(session => session.id)))
            .map(summary => [String(summary.ownerSessionId), summary]));
        return visible.map(session => {
            const projectId = projects.get(String(session.taskId)) ?? null;
            const source = meta.get(String(session.nativeSessionId));
            if (session.agentType !== 'codex-cli' || !source) return { ...session, projectId };
            const summary = stats.get(String(session.id));
            return { ...session, projectId, sourceKind: source.sourceKind,
                sourceStartedAt: minimum([source.startedAt, summary?.startedAt as string | null]),
                lastActivityAt: maximum([summary?.lastStartedAt as string | null, summary?.completedAt as string | null]),
                turnCount: Number(summary?.turnCount ?? 0) };
        });
    }
    rounds(sessionId: string): Row[] {
        return this.store.rows(`SELECT r.* FROM codex_rounds r WHERE ownerSessionId=? AND EXISTS(SELECT 1 FROM traces t JOIN codex_event_meta m ON m.traceId=t.id JOIN codex_event_sources es ON es.sourceId=m.sourceId WHERE t.conversationId=r.conversationId AND NOT(json_extract(t.message,'$.role')='system' AND coalesce(json_extract(t.raw,'$.type'),'') IN ('memos-bind-operation','memos-skill-read'))) ORDER BY r.startedAt,(SELECT MIN(m.sourceOrdinal) FROM traces t JOIN codex_event_meta m ON m.traceId=t.id JOIN sessions s ON s.id=r.ownerSessionId WHERE t.conversationId=r.conversationId AND m.originSessionId=s.nativeSessionId AND json_extract(t.message,'$.role')='user'),r.rootTurnId`, sessionId);
    }
    roundPage(id: string, page: number, size: number, unit: 'trace' | 'turn') {
        const all = this.rounds(id), selected = unit === 'turn' ? all.slice((page - 1) * size, page * size) : all;
        const groups = selected.map(round => ({ ...round, captureStatus: String(round.captureStatus), executionStatus: String(round.executionStatus), id: String(round.conversationId), roundNumber: all.findIndex(item => item.conversationId === round.conversationId) + 1, gaps: JSON.parse(String(round.gaps)), uploadOutOfDate: !!round.snapshotHash && round.snapshotHash !== round.eventSetHash, traces: this.orderedRoundRecords(String(round.conversationId)).filter(row => !isTraceControl({ sourceId: String(row.sourceId), raw: row.raw, message: row.message as Message })) }));
        const session = this.decorateSessions([this.store.session(id)! as unknown as Row])[0] ?? this.store.session(id)!;
        return { session, groups, turns: all, total: all.length };
    }
    detail(id: string, page: number, size: number, unit: 'trace' | 'turn') {
        const { session, groups, turns: all } = this.roundPage(id, page, size, unit);
        const completeTraces = groups.flatMap(group => group.traces);
        const traces = unit === 'turn' ? completeTraces : completeTraces.slice((page - 1) * size, page * size);
        return { session, turns: all, traces, groups: unit === 'turn' ? groups : undefined, recalls: this.store.rows('SELECT * FROM recalls WHERE sessionId=? ORDER BY createdAt', id).map(row => ({ ...row, data: JSON.parse(String(row.data)) })), batches: this.store.sessionBatches(id), total: unit === 'turn' ? all.length : completeTraces.length, page, size };
    }
}
