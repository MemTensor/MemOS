import { createHash } from 'node:crypto';
import { historyLimits, shiftCalendarMonths } from '../config/config.ts';
import { isoTime } from '../adapters/_shared/transcript.ts';
import type { CodexReaderState, CodexRecord, CodexSnapshot } from '../adapters/codex-cli/types.ts';
import type { Store } from './store.ts';

/** Existing hashes have no reversible clock. Start their grace period once,
 * and keep them until the reader can supply trustworthy source evidence. */
export function migrateSourceRetention(store: Store) {
    const { db } = store;
    db.exec('SAVEPOINT source_retention');
    try {
        const has = (table:string, column:string) => store.rows('PRAGMA table_info('+table+')').some(row=>row.name===column);
        if (!has('sessions','lastEvictedAt')) db.exec('ALTER TABLE sessions ADD COLUMN lastEvictedAt TEXT');
        const now = new Date().toISOString();
        if (!has('expired_trace_sources','evictedAt')) {
            db.exec(`ALTER TABLE expired_trace_sources ADD COLUMN evictedAt TEXT;
                ALTER TABLE expired_trace_sources ADD COLUMN sourceTime TEXT;
                ALTER TABLE expired_trace_sources ADD COLUMN completedAt TEXT;
                ALTER TABLE expired_trace_sources ADD COLUMN scopeId TEXT`);
            db.prepare('UPDATE expired_trace_sources SET evictedAt=?').run(now);
            db.prepare(`UPDATE sessions AS s SET lastEvictedAt=? WHERE EXISTS(
                SELECT 1 FROM expired_trace_sources e WHERE e.agentType=s.agentType AND e.nativeSessionId=s.nativeSessionId)
                OR (s.agentType='codex-cli' AND s.id IN (
                    SELECT m.ownerSessionId FROM codex_execution_map m WHERE EXISTS(
                        SELECT 1 FROM expired_trace_sources e
                        WHERE e.agentType='codex-cli' AND e.nativeSessionId=m.nativeSessionId)))`).run(now);
        }
        if (!has('expired_trace_sources','covered')) db.exec('ALTER TABLE expired_trace_sources ADD COLUMN covered INTEGER NOT NULL DEFAULT 0');
        if (!has('native_checkpoints','activityAt')) {
            db.exec('ALTER TABLE native_checkpoints ADD COLUMN activityAt TEXT');
            db.prepare('UPDATE native_checkpoints SET activityAt=?').run(now);
        }
        if (store.row("SELECT 1 FROM sqlite_master WHERE name='codex_sources'") && !has('codex_sources','activityAt')) {
            db.exec('ALTER TABLE codex_sources ADD COLUMN activityAt TEXT');
            db.prepare(`UPDATE codex_sources SET activityAt=coalesce(
                CASE WHEN json_valid(state) THEN strftime('%Y-%m-%dT%H:%M:%fZ',json_extract(state,'$.modifiedAt')/1000.0,'unixepoch') END,
                updatedAt,?)`).run(now);
        }
        db.exec(`CREATE INDEX IF NOT EXISTS expired_source_age ON expired_trace_sources(evictedAt) WHERE sourceTime IS NOT NULL;
            CREATE INDEX IF NOT EXISTS codex_source_parent ON codex_source_meta(parentNativeSessionId);
            CREATE INDEX IF NOT EXISTS native_checkpoint_age ON native_checkpoints(activityAt);
            RELEASE source_retention`);
    } catch (error) { db.exec('ROLLBACK TO source_retention; RELEASE source_retention'); throw error; }
}

/** Called inside the metadata transaction. A changed installation already
 * excludes earlier timed records. An unrelated new message with no clock is
 * still accepted, so an unverified hash cannot be retired on age alone. */
export function pruneSourceRetention(store: Store, cutoff: string, jobs: boolean) {
    const { db } = store;
    const retired = db.prepare(`DELETE FROM expired_trace_sources AS e WHERE evictedAt<? AND sourceTime IS NOT NULL
        AND sourceTime<? AND (completedAt IS NULL OR completedAt<?)
        AND (EXISTS(SELECT 1 FROM agent_capture_periods p WHERE p.agentType=e.agentType
            AND p.endedAt IS NULL AND p.startedAt>e.sourceTime)
            OR (covered=1 AND EXISTS(SELECT 1 FROM native_checkpoints c WHERE c.agentType='codex-cli' AND c.source=e.nativeSessionId)))
        ${jobs ? `AND NOT EXISTS(SELECT 1 FROM auto_history_jobs j WHERE j.phase IN ('scan','upload','failed')
            AND (j.scopeId=e.scopeId OR e.scopeId IS NULL)
            AND j.windowStart<=coalesce(e.completedAt,e.evictedAt) AND j.cutoff>=e.sourceTime)` : ''}`).run(cutoff,cutoff,cutoff);
    db.prepare(`DELETE FROM native_checkpoints AS c WHERE activityAt<? AND (agentType<>'codex-cli'
        OR EXISTS(SELECT 1 FROM agent_capture_periods p WHERE p.agentType='codex-cli' AND p.endedAt IS NULL AND p.startedAt>c.activityAt))`).run(cutoff);
    const hasReaders = store.row("SELECT 1 FROM sqlite_master WHERE name='codex_sources'");
    const removed = hasReaders && db.prepare(`DELETE FROM codex_sources AS c WHERE activityAt<?
        AND NOT EXISTS(SELECT 1 FROM codex_event_sources s WHERE s.sourcePath=c.path)
        AND NOT EXISTS(SELECT 1 FROM codex_context_reservations r WHERE r.nativeSessionId=c.nativeSessionId)`).run(cutoff);
    // An abandoned child can lack a round map. Do not let it pin its source metadata forever.
    const detached = db.prepare(`DELETE FROM codex_execution_sources WHERE rowid IN (
        SELECT e.rowid FROM codex_execution_sources e
        WHERE coalesce(e.completedAt,e.startedAt)<?
        AND NOT EXISTS(SELECT 1 FROM codex_execution_map m WHERE m.nativeSessionId=e.nativeSessionId AND m.nativeTurnId=e.nativeTurnId)
        AND NOT EXISTS(SELECT 1 FROM codex_rounds r WHERE r.rootTurnId=e.rootTurnId)
        AND NOT EXISTS(SELECT 1 FROM codex_context_reservations r WHERE r.nativeSessionId=e.nativeSessionId AND r.nativeTurnId=e.nativeTurnId)
        AND NOT EXISTS(SELECT 1 FROM codex_event_meta m WHERE m.originSessionId=e.nativeSessionId AND m.nativeTurnId=e.nativeTurnId)
        ${hasReaders ? 'AND NOT EXISTS(SELECT 1 FROM codex_sources c WHERE c.path=e.sourcePath)' :
            'AND NOT EXISTS(SELECT 1 FROM codex_source_meta m WHERE m.sourcePath=e.sourcePath)'}
        LIMIT 500)`).run(cutoff);
    const metadata = db.prepare(`DELETE FROM codex_source_meta AS m
        WHERE ${hasReaders ? 'NOT EXISTS(SELECT 1 FROM codex_sources c WHERE c.path=m.sourcePath) AND' : ''}
        NOT EXISTS(SELECT 1 FROM codex_execution_sources e WHERE e.sourcePath=m.sourcePath)
        AND NOT EXISTS(SELECT 1 FROM codex_event_sources e WHERE e.sourcePath=m.sourcePath)
        AND NOT EXISTS(SELECT 1 FROM codex_context_reservations r WHERE r.nativeSessionId=m.nativeSessionId)
        AND NOT EXISTS(SELECT 1 FROM codex_source_meta child WHERE child.parentNativeSessionId=m.nativeSessionId)
        AND (m.startedAt IS NULL OR m.startedAt<?)`).run(cutoff);
    return !!(retired.changes || removed?.changes || detached.changes || metadata.changes);
}

export function sourceCutoff() { return shiftCalendarMonths(new Date(),-historyLimits.months).toISOString(); }

// A single current position per native rollout. An ordinal by itself cannot
// prove continuity after a rewrite. Match the ordered identities and clocks
// before suppressing a prefix in a cold read or a mirror.
interface Progress { ordinal:number; digest:string; through:string; cwd:string }
const extend = (digest:string, record:CodexRecord) => createHash('sha256')
    .update(JSON.stringify([digest,record.sourceOrdinal,record.sourceId,record.message])).digest('hex');
function progress(store:Store,snapshot:CodexSnapshot): Progress | undefined {
    const row = store.row("SELECT revision FROM native_checkpoints WHERE agentType='codex-cli' AND source=?",snapshot.nativeSessionId);
    if (row) return JSON.parse(String(row.revision));
}
function ordered(snapshot:CodexSnapshot) {
    return snapshot.turns.flatMap(turn=>turn.records).sort((a,b)=>a.sourceOrdinal-b.sourceOrdinal || a.sourceId.localeCompare(b.sourceId));
}
export function omitCodexPrefix(store:Store,snapshot:CodexSnapshot) {
    const prior = progress(store,snapshot);
    if (!prior || prior.cwd!==snapshot.cwd) return;
    const prefix = ordered(snapshot).filter(r=>r.sourceOrdinal<=prior.ordinal);
    if (!prefix.length || prefix.reduce(extend,'')!==prior.digest) return;
    snapshot.turns = snapshot.turns.filter(turn=>{
        const before = turn.records.length;
        turn.records = turn.records.filter(record=>record.sourceOrdinal>prior.ordinal);
        if (turn.records.length && turn.records.length<before && !turn.gaps.includes('expired_user')) turn.gaps.push('expired_user');
        return !before || turn.records.length>0;
    });
    return prior.digest;
}

export function rememberCodexPrefix(store:Store,state:CodexReaderState) {
    const snapshot = state.parser.snapshot;
    if (state.byteOffset!==state.observedSize || state.parser.pending.length || snapshot.gaps.length || snapshot.rolledBack) return;
    const prior = progress(store,snapshot);
    if (prior && (prior.cwd!==snapshot.cwd || prior.digest!==state.parser.expiredPrefix)) return;
    if (!prior && snapshot.turns.some(turn=>turn.gaps.includes('expired_user'))) return;
    const known = new Set(snapshot.turns.filter(turn=>turn.status==='completed' && !turn.gaps.length)
        .flatMap(turn=>turn.records));
    let digest = prior?.digest ?? '', ordinal = prior?.ordinal ?? -1, through = prior?.through ?? '';
    const verified:string[] = [];
    for (const record of ordered(snapshot)) {
        const time = isoTime(record.message.chat_time);
        if (!time || !known.has(record) || record.originSessionId!==snapshot.nativeSessionId || record.sourceOrdinal<=ordinal) break;
        const id = 'codex:v2:'+JSON.stringify([snapshot.nativeSessionId,record.sourceId]);
        if (!store.isExpiredSource('codex-cli',snapshot.nativeSessionId,id,time)) break;
        verified.push(createHash('sha256').update(id).digest('hex'));
        ordinal = record.sourceOrdinal;
        digest = extend(digest,record);
        if (time>through) through=time;
    }
    if (!verified.length) return;
    state.parser.expiredPrefix=digest;
    store.db.prepare(`INSERT OR REPLACE INTO native_checkpoints(agentType,source,revision,activityAt)
        VALUES('codex-cli',?,?,?)`).run(snapshot.nativeSessionId,JSON.stringify({ordinal,digest,through,cwd:snapshot.cwd}),through);
    store.db.prepare(`UPDATE expired_trace_sources SET covered=1 WHERE agentType='codex-cli' AND nativeSessionId=?
        AND sourceHash IN (SELECT value FROM json_each(?))`).run(snapshot.nativeSessionId,JSON.stringify(verified));
}
