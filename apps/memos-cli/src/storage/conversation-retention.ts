import type { Store } from './store.ts';

// Called in the metadata transaction, after releasing expired receipts and contexts.
export function pruneConversations(store: Store, cutoff: string, aliases: unknown[]) {
    const db = store.db;
    const jobs = store.row("SELECT 1 FROM sqlite_master WHERE name='auto_history_jobs'");
    const finish = (field:string) => `CASE WHEN julianday(${field})<=julianday(:now) THEN julianday(${field}) ELSE 0 END`;
    const completed = `max(${finish('u.completedAt')},${finish('r.completedAt')})`;
    const turns = db.prepare(`SELECT u.id,u.nativeKey FROM turns u JOIN sessions s ON s.id=u.sessionId
        LEFT JOIN codex_rounds r ON r.conversationId=u.id
        WHERE u.createdAt<:cutoff AND ${completed}<julianday(:cutoff)
        AND NOT EXISTS(SELECT 1 FROM traces WHERE conversationId=u.id)
        AND NOT EXISTS(SELECT 1 FROM batches WHERE conversationId=u.id)
        AND NOT EXISTS(SELECT 1 FROM history_receipts WHERE turnId=u.id)
        AND NOT EXISTS(SELECT 1 FROM codex_context_reservations WHERE conversationId=u.id AND createdAt>=:cutoff)
        AND NOT EXISTS(SELECT 1 FROM create_contexts c WHERE c.agentType=s.agentType AND c.nativeSessionId=s.nativeSessionId
            AND c.current=1 AND turn_key(c.nativeTurnId)=u.nativeKey)
        AND NOT EXISTS(SELECT 1 FROM pending_fragments WHERE sessionId=s.id)
        ${jobs ? `AND NOT EXISTS(SELECT 1 FROM auto_history_jobs j WHERE j.scopeId=coalesce(u.scopeId,s.objectId)
            AND j.phase IN ('scan','upload','failed') AND coalesce(nullif(${completed},0),julianday(u.createdAt))
                BETWEEN julianday(j.windowStart) AND julianday(j.cutoff))` : ''}
        ORDER BY u.createdAt LIMIT 500`).all({cutoff,now:new Date().toISOString()});
    if (turns.length) {
        const ids = JSON.stringify(turns.map(turn=>turn.id));
        db.prepare(`DELETE FROM codex_execution_sources WHERE (nativeSessionId,nativeTurnId) IN
            (SELECT nativeSessionId,nativeTurnId FROM codex_execution_map WHERE conversationId IN (SELECT value FROM json_each(?)))`).run(ids);
        for (const table of ['codex_context_reservations','codex_execution_map','codex_rounds'])
            db.prepare(`DELETE FROM ${table} WHERE conversationId IN (SELECT value FROM json_each(?))`).run(ids);
        db.prepare('UPDATE sessions SET currentTurnId=NULL WHERE currentTurnId IN (SELECT value FROM json_each(?))').run(ids);
        db.prepare('DELETE FROM turns WHERE id IN (SELECT value FROM json_each(?))').run(ids);
    }
    const keys = [...aliases,...turns.map(turn=>turn.nativeKey)];
    if (keys.length) db.prepare(`DELETE FROM internal_id_values AS a WHERE kind='turn'
        AND key IN (SELECT value FROM json_each(?)) AND NOT EXISTS(SELECT 1 FROM turns WHERE nativeKey=a.key)`).run(JSON.stringify(keys));

    // Source hashes use native identities. They need no permanent session or task row.
    db.prepare(`DELETE FROM sessions WHERE id IN (SELECT s.id FROM sessions s WHERE s.createdAt<?
        AND NOT EXISTS(SELECT 1 FROM turns WHERE sessionId=s.id)
        AND NOT EXISTS(SELECT 1 FROM traces WHERE sessionId=s.id)
        AND NOT EXISTS(SELECT 1 FROM batches WHERE sessionId=s.id)
        AND NOT EXISTS(SELECT 1 FROM recalls WHERE sessionId=s.id)
        AND NOT EXISTS(SELECT 1 FROM pending_fragments WHERE sessionId=s.id)
        AND NOT EXISTS(SELECT 1 FROM codex_rounds WHERE ownerSessionId=s.id)
        AND NOT EXISTS(SELECT 1 FROM codex_execution_map WHERE ownerSessionId=s.id)
        AND NOT EXISTS(SELECT 1 FROM sessions WHERE parentNativeSessionId=s.nativeSessionId AND agentType=s.agentType)
        AND NOT EXISTS(SELECT 1 FROM bindings WHERE objectId IN (s.id,s.taskId))
        AND (s.lastEvictedAt IS NULL OR s.lastEvictedAt<?)
        AND NOT EXISTS(SELECT 1 FROM create_contexts WHERE agentType=s.agentType AND nativeSessionId=s.nativeSessionId)
        LIMIT 500)`).run(cutoff,cutoff);
    db.prepare(`DELETE FROM tasks WHERE id IN (SELECT t.id FROM tasks t WHERE t.createdAt<?
        AND NOT EXISTS(SELECT 1 FROM sessions WHERE taskId=t.id)
        AND NOT EXISTS(SELECT 1 FROM bindings WHERE objectId=t.id)
        AND NOT EXISTS(SELECT 1 FROM batches WHERE objectId=t.id) LIMIT 500)`).run(cutoff);
    // Only this namespace is generated exclusively for trace grouping.
    db.prepare(`DELETE FROM projects WHERE id LIKE 'codex-cli-project:%' AND createdAt<?
        AND NOT EXISTS(SELECT 1 FROM tasks WHERE projectId=projects.id)
        AND NOT EXISTS(SELECT 1 FROM project_agents WHERE projectId=projects.id)
        AND NOT EXISTS(SELECT 1 FROM bindings WHERE objectId=projects.id)`).run(cutoff);
}
