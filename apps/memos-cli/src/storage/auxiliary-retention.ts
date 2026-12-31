import type { DatabaseSync } from 'node:sqlite';
import type { Store } from './store.ts';

const receipts = ['claude_receipts', 'copilot_receipts', 'cursor_receipts'] as const;
type ReceiptTable = typeof receipts[number];

function exists(db: DatabaseSync, table: string) {
    return !!db.prepare("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?").get(table);
}

// Legacy rows have no reliable receipt clock. Give them one window starting at migration.
export function initializeReceiptClock(db: DatabaseSync, table: ReceiptTable | 'create_hosts' | 'mcp_tool_contexts' | 'space_names' | 'space_domains') {
    if (!db.prepare(`PRAGMA table_info(${table})`).all().some(column => column.name === 'receivedAt'))
        db.exec(`ALTER TABLE ${table} ADD COLUMN receivedAt TEXT`);
    db.prepare(`UPDATE ${table} SET receivedAt=? WHERE receivedAt IS NULL`).run(new Date().toISOString());
}

export function initializeAuxiliaryRetention(db: DatabaseSync) {
    for (const table of receipts) if (exists(db, table)) initializeReceiptClock(db, table);
    for (const table of ['create_hosts', 'mcp_tool_contexts', 'space_names', 'space_domains'] as const)
        initializeReceiptClock(db, table);
    for (const table of ['diagnostics', 'cloud_diagnostics', 'mcp_submissions'])
        db.exec(`CREATE INDEX IF NOT EXISTS ${table}_expiry ON ${table}(createdAt)`);
}

// Runs inside the metadata transaction. Keep each pass bounded even on the first upgrade.
export function pruneAuxiliary(store: Store, cutoff: string, week: string) {
    const db = store.db;
    function prune(table: string, condition: string, values: (string | number)[] = [], key = 'rowid') {
        db.prepare(`DELETE FROM ${table} WHERE (${key}) IN
            (SELECT ${key} FROM ${table} AS x WHERE ${condition} LIMIT 500)`).run(...values);
    }
    for (const table of ['diagnostics', 'cloud_diagnostics']) prune(table, 'createdAt<=?', [week]);
    prune('mcp_submissions', 'createdAt<?', [cutoff]);
    if (exists(db, 'codex_receipts')) prune('codex_receipts', "createdAt<? OR (status IN ('processed','filtered') AND createdAt<=?)", [cutoff, week]);
    for (const table of receipts) if (exists(db, table)) prune(table, 'receivedAt<?', [cutoff]);

    // Context start time constrains live upload even after a turn ends. Keep that evidence
    // while its turn exists, but never keep the request or result just for the timestamp.
    db.prepare(`UPDATE create_contexts SET current=0,endedAt=coalesce(endedAt,startedAt)
        WHERE current=1 AND startedAt<?`).run(cutoff);
    db.prepare(`UPDATE create_contexts SET request=NULL,result=NULL WHERE endedAt<=?
        AND (request IS NOT NULL OR result IS NOT NULL)`).run(week);
    prune('create_contexts', `current=0 AND coalesce(endedAt,startedAt)<=? AND NOT EXISTS (
        SELECT 1 FROM sessions s JOIN turns t ON t.sessionId=s.id
        WHERE s.agentType=x.agentType AND s.nativeSessionId=x.nativeSessionId AND t.nativeKey=turn_key(x.nativeTurnId))`, [week]);
    // Discard obsolete tokens as soon as their turn closes. An empty context is the
    // existing refusal marker: deleting the ID now would silently allow reuse.
    db.exec(`UPDATE mcp_tool_contexts SET context='' WHERE rowid IN (
        SELECT x.rowid FROM mcp_tool_contexts x WHERE x.context<>'' AND NOT EXISTS (
            SELECT 1 FROM create_contexts c WHERE c.agentType=x.agentType AND c.nativeSessionId=x.nativeSessionId
            AND c.current=1 AND c.endedAt IS NULL AND x.context LIKE 'mcp.'||c.rowid||'.%') LIMIT 500)`);
    const session = 'EXISTS (SELECT 1 FROM sessions s WHERE s.agentType=x.agentType AND s.nativeSessionId=x.nativeSessionId)';
    const context = 'EXISTS (SELECT 1 FROM create_contexts c WHERE c.agentType=x.agentType AND c.nativeSessionId=x.nativeSessionId)';
    prune('mcp_tool_contexts', `receivedAt<? AND NOT ${session} AND NOT ${context}`, [cutoff]);
    prune('create_hosts', `accessRevoked=0 AND receivedAt<? AND NOT ${session} AND NOT ${context}
        AND NOT EXISTS (SELECT 1 FROM create_hosts h WHERE h.agentType=x.agentType AND h.parentNativeSessionId=x.nativeSessionId)`, [cutoff]);
    prune('auto_space_attempts', `NOT EXISTS (SELECT 1 FROM bindings b WHERE b.objectId=x.scopeId
        AND b.connectionId=x.connectionId AND b.triggerSession=x.nativeSessionId
        AND (b.status='creating' OR b.pendingSpaceId IS NOT NULL OR b.triggerAt>=?))
        AND NOT EXISTS (SELECT 1 FROM sessions s WHERE s.objectId=x.scopeId AND s.nativeSessionId=x.nativeSessionId)
        AND NOT EXISTS (SELECT 1 FROM project_agents a JOIN create_hosts h ON h.agentType=a.agentType
            WHERE a.id=x.scopeId AND h.nativeSessionId=x.nativeSessionId)`, [cutoff], 'scopeId,connectionId,nativeSessionId');
    const binding = 'b.objectId=x.scopeId AND b.connectionId=x.connectionId AND b.spaceId=x.spaceId';
    prune('creation_upload_grants', `NOT EXISTS (SELECT 1 FROM bindings b WHERE ${binding} AND b.boundAt=x.boundAt)
        OR (boundAt<? AND NOT EXISTS (SELECT 1 FROM sessions s JOIN turns t ON t.sessionId=s.id
            WHERE coalesce(t.scopeId,s.objectId)=x.scopeId AND s.nativeSessionId=x.nativeSessionId AND t.nativeKey=turn_key(x.nativeTurnId)))`, [cutoff]);
    prune('create_space_boundaries', `startedAfter<? AND NOT EXISTS (SELECT 1 FROM bindings b WHERE ${binding})
        AND NOT EXISTS (SELECT 1 FROM sessions s WHERE s.objectId=x.scopeId)
        AND NOT EXISTS (SELECT 1 FROM turns t WHERE t.scopeId=x.scopeId)
        AND NOT EXISTS (SELECT 1 FROM batches b WHERE b.objectId=x.scopeId)`, [cutoff]);

    const jobs = exists(db, 'auto_history_jobs');
    for (const table of ['capture_windows', 'agent_capture_periods']) {
        const owner = table === 'capture_windows' ? 'j.scopeId=x.scopeId'
            : 'j.scopeId IN (SELECT id FROM project_agents WHERE agentType=x.agentType)';
        const busy = jobs ? ` AND NOT EXISTS (SELECT 1 FROM auto_history_jobs j WHERE ${owner}
            AND j.phase IN ('scan','upload','failed') AND j.windowStart<=x.endedAt AND j.cutoff>=x.startedAt)` : '';
        prune(table, 'endedAt<?' + busy, [cutoff]);
    }

    prune('project_overviews', `(fetchedAt IS NULL OR fetchedAt<?) AND NOT EXISTS (SELECT 1 FROM bindings b WHERE ${binding})`, [cutoff]);
    const unbound = 'NOT EXISTS (SELECT 1 FROM bindings b WHERE b.connectionId=x.connectionId AND b.spaceId=x.spaceId)';
    for (const table of ['space_names', 'space_domains'])
        db.prepare(`UPDATE ${table} SET receivedAt=? WHERE receivedAt IS NULL`).run(new Date().toISOString());
    prune('space_domains', `${unbound} AND receivedAt<?`, [cutoff]);
    prune('space_names', `${unbound} AND accessStatus<>'denied' AND
        (checkedAt<? OR (checkedAt IS NULL AND receivedAt<?))`, [Date.parse(cutoff), cutoff], 'connectionId,spaceId');
}
