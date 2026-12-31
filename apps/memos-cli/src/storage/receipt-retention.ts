import type { Store } from './store.ts';

// An automatic replay can still use an older window. Once scanning finishes, its
// remaining manifest (including native turns with no localId) narrows that window.
const manifest = `, manifest AS MATERIALIZED (
    SELECT m.jobId,json_extract(item.value,'$.localId') AS localId,
        json_extract(item.value,'$.sessionId') AS sessionId,turn_key(json_extract(item.value,'$.turnKey')) AS nativeKey
    FROM auto_history_jobs j JOIN auto_history_sessions m ON m.jobId=j.id JOIN json_each(m.turns) item
    WHERE j.scopeId IN (SELECT objectId FROM candidates) AND j.phase IN ('upload','failed'))`;

const frozen = `EXISTS(
    SELECT 1 FROM auto_history_jobs j JOIN bindings x ON x.objectId=j.scopeId AND x.spaceId=j.spaceId
        AND x.boundAt=j.cutoff AND x.connectionId=d.connectionId
    WHERE j.scopeId=h.objectId AND j.spaceId=d.spaceId AND j.phase IN ('scan','upload','failed')
        AND h.age BETWEEN julianday(j.windowStart) AND julianday(j.cutoff)
        AND (j.phase='scan'
            OR (j.phase='failed' AND NOT EXISTS(SELECT 1 FROM auto_history_sessions WHERE jobId=j.id))
            OR (j.id,h.turnId) IN (SELECT jobId,localId FROM manifest WHERE localId IS NOT NULL)
            OR (j.id,h.nativeSessionId,h.nativeKey) IN (SELECT jobId,sessionId,nativeKey FROM manifest)
            OR (h.rootTurnId IS NOT NULL AND (j.id,h.nativeSessionId,turn_key(h.rootTurnId)) IN
                (SELECT jobId,sessionId,nativeKey FROM manifest))))`;

const unresolved = `d.acceptanceUnknown=1 OR d.status IN ('pending','sending','blocked','deferred')
    OR (d.status='accepted' AND nullif(trim(d.taskId),'') IS NULL)`;

export function pruneReceipts(store: Store, page: string, cutoff: string, jobs: boolean) {
    const now = new Date().toISOString();
    // Codex may have only a round completion. Ignore invalid/future clocks and
    // fall back to the original batch creation only if neither finish is usable.
    store.db.prepare(`WITH candidates AS MATERIALIZED (
        SELECT r.rowid AS rid,r.turnId,r.batchId,r.targets,r.temporary,b.objectId,u.nativeKey,s.nativeSessionId,c.rootTurnId,
            coalesce(nullif(max(
                CASE WHEN julianday(u.completedAt)<=julianday(:now) THEN julianday(u.completedAt) ELSE 0 END,
                CASE WHEN julianday(c.completedAt)<=julianday(:now) THEN julianday(c.completedAt) ELSE 0 END),0),
                CASE WHEN julianday(b.createdAt)<=julianday(:now) THEN julianday(b.createdAt) ELSE 0 END) AS age
        FROM history_receipts r JOIN batches b ON b.id=r.batchId
        LEFT JOIN turns u ON u.id=r.turnId LEFT JOIN sessions s ON s.id=b.sessionId
        LEFT JOIN codex_rounds c ON c.conversationId=r.turnId
        WHERE r.batchId IN (SELECT value FROM json_each(:page))) ${jobs ? manifest : ''}
        DELETE FROM history_receipts WHERE rowid IN (
            SELECT h.rid FROM candidates h WHERE NOT EXISTS(
                SELECT 1 FROM batch_deliveries d WHERE d.batchId=h.batchId
                AND (h.targets IS NULL OR (h.temporary=1 AND d.status IN ('pending','sending'))
                    OR EXISTS(SELECT 1 FROM json_each(h.targets) WHERE value=json_array(d.connectionId,d.spaceId)))
                AND (${unresolved} OR (
                    (d.status NOT IN ('failed','cancelled','expired','skipped') OR nullif(trim(d.taskId),'') IS NOT NULL)
                    AND (h.age>=julianday(:cutoff) ${jobs ? 'OR '+frozen : ''})))))`).run({page,cutoff,now});

    // The receipt's time window is independent of the task ownership check used by status.
    const old = store.rows(`SELECT b.id FROM batches b WHERE b.id IN (SELECT value FROM json_each(?))
        AND octet_length(b.messages)=2 AND b.messages='[]'
        AND b.status NOT IN ('pending','sending','deferred')
        AND NOT EXISTS(SELECT 1 FROM history_receipts WHERE batchId=b.id)
        AND NOT EXISTS(SELECT 1 FROM batch_traces WHERE batchId=b.id)
        AND NOT EXISTS(SELECT 1 FROM traces WHERE batchId=b.id)
        AND NOT EXISTS(SELECT 1 FROM traces WHERE conversationId=b.conversationId)
        ${jobs ? "AND b.id NOT IN (SELECT batchId FROM auto_history_jobs WHERE batchId IS NOT NULL)" : ""}
        AND NOT EXISTS(SELECT 1 FROM batch_deliveries d WHERE d.batchId=b.id AND
            (${unresolved} OR (nullif(trim(d.taskId),'') IS NOT NULL AND coalesce(d.acceptedAt,d.enqueuedAt) BETWEEN ? AND ?)))
        AND NOT coalesce(julianday(b.createdAt) BETWEEN julianday(?) AND julianday(?),0)`,
        page,Date.parse(cutoff),Date.parse(now),cutoff,now);
    if (!old.length) return;
    const ids = JSON.stringify(old.map(row=>row.id));
    store.db.prepare('DELETE FROM batch_deliveries WHERE batchId IN (SELECT value FROM json_each(?))').run(ids);
    store.db.prepare('DELETE FROM batches WHERE id IN (SELECT value FROM json_each(?))').run(ids);
}
