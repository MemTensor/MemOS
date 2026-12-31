import type { Store, Session } from './store.ts';
import type { DatabaseSync } from 'node:sqlite';
import { DirectoryConflict } from './directory-identity.ts';

type Destination = { spaceId: string; boundAt: string; history?: boolean; waiting?: boolean };
type Evidence = {
    sessionId?: string; nativeSessionId?: string; agentType?: string; cwd?: string; turnId?: string; batchId?: string;
    spaceIds?: string[]; connectionId?: string; scopeId?: string; status?: string;
    jobId?: number; attempts?: number; httpStatus?: number; businessCode?: string | number;
};

// Old pending reservations are already valid snapshots. For older queued or
// completed work, retain the original destinations even if their grants ended.
export function migrateUploadTargets(db: DatabaseSync) {
    if (!db.prepare('PRAGMA table_info(local_turn_state)').all().some(c => c.name === 'pendingTargets')) return;
    db.exec('DROP INDEX IF EXISTS pending_local_turns; ALTER TABLE local_turn_state RENAME COLUMN pendingTargets TO uploadTargets');
    const has = (table:string) => db.prepare("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?").get(table);
    const deliveries = has('batch_deliveries') && db.prepare('PRAGMA table_info(batch_deliveries)').all().some(c=>c.name==='connectionId');
    db.exec(`WITH evidence AS (
        SELECT b.conversationId AS turnId,b.objectId,b.connectionId,j.value AS spaceId,0 AS historical
          FROM batches b JOIN json_each(b.spaceIds) j WHERE b.conversationId IS NOT NULL
        ${deliveries ? `UNION SELECT b.conversationId,b.objectId,d.connectionId,d.spaceId,d.kind='history'
          FROM batch_deliveries d JOIN batches b ON b.id=d.batchId WHERE b.conversationId IS NOT NULL
          UNION SELECT t.conversationId,b.objectId,d.connectionId,d.spaceId,d.kind='history'
          FROM batch_deliveries d JOIN batches b ON b.id=d.batchId JOIN batch_traces bt ON bt.batchId=b.id JOIN traces t ON t.id=bt.traceId
          ${has('history_receipts') ? `UNION SELECT r.turnId,b.objectId,d.connectionId,d.spaceId,d.kind='history'
          FROM history_receipts r JOIN batch_deliveries d ON d.batchId=r.batchId JOIN batches b ON b.id=r.batchId` : ''}` : ''}
    ), owners AS (
        SELECT turnId,objectId,connectionId,spaceId,min(historical) AS historical FROM evidence
        GROUP BY turnId,objectId,connectionId,spaceId
    )
    INSERT INTO local_turn_state(conversationId,connectionId,uploadTargets)
    SELECT e.turnId,CASE WHEN count(DISTINCT e.connectionId)=1 THEN min(e.connectionId) END,
        json_group_array(json_object('spaceId',e.spaceId,'boundAt',b.boundAt,'history',nullif(e.historical,0)))
    FROM owners e JOIN turns u ON u.id=e.turnId
    LEFT JOIN bindings b ON b.objectId=e.objectId AND b.connectionId=e.connectionId AND b.spaceId=e.spaceId
    GROUP BY e.turnId
    ON CONFLICT(conversationId) DO UPDATE SET connectionId=excluded.connectionId,uploadTargets=excluded.uploadTargets
    WHERE local_turn_state.uploadTargets IS NULL`);
}

export class UploadTargets {
    private store: Store;
    constructor(store: Store) { this.store = store; }

    // Only local identifiers and routing metadata. Never serialize host payloads,
    // cloud errors, authentication data, or message bodies into this log.
    report(reason: string, evidence: Evidence) {
        this.store.tryDiagnostic('upload', () => this.record(reason, evidence));
    }

    private record(reason: string, evidence: Evidence) {
        if (!this.store.memory.writable) return;
        const session = evidence.sessionId ? this.store.session(evidence.sessionId,evidence.turnId) : undefined;
        const scopeId = evidence.scopeId ?? session?.objectId;
        const scope = scopeId ? this.store.memory.get(scopeId) : undefined;
        const cwd = evidence.cwd ?? (scope && session?.objectId !== scope.id ? scope.root : session?.cwd) ?? scope?.root;
        const agentType = evidence.agentType ?? session?.agentType ?? scope?.agentType;
        const candidates = !scope && cwd && agentType ? this.store.rows(`SELECT DISTINCT b.spaceId
            FROM projects p JOIN project_agents a ON a.projectId=p.id JOIN bindings b ON b.objectId=a.id
            WHERE a.agentType=? AND p.root=? AND b.spaceId IS NOT NULL`,agentType,cwd).map(r=>String(r.spaceId)) : [];
        const message = JSON.stringify({event:'upload_target',reason,...evidence,agentType,cwd:cwd ?? null,root:scope?.root,
            scopeId,spaceIds:evidence.spaceIds ?? scope?.spaceIds ?? [],currentSpaceIds:scope?.spaceIds ?? candidates,
            connectionId:evidence.connectionId ?? scope?.connectionId,
            businessCode:/^[0-9]{1,12}$/.test(String(evidence.businessCode)) ? evidence.businessCode : undefined});
        if (!this.store.row('SELECT 1 FROM (SELECT message FROM diagnostics ORDER BY id DESC LIMIT 50) WHERE message=?',message))
            this.store.diagnostic(message);
    }

    private claim(turnId: string, connectionId: string, targets: Destination[]) {
        // The first writer owns the entire target set, before fan-out or capacity checks.
        this.store.db.prepare(`INSERT INTO local_turn_state(conversationId,connectionId,uploadTargets,claimedAt) VALUES(?,?,?,?)
            ON CONFLICT(conversationId) DO UPDATE SET connectionId=excluded.connectionId,uploadTargets=excluded.uploadTargets,claimedAt=excluded.claimedAt
            WHERE local_turn_state.uploadTargets IS NULL`).run(turnId,connectionId,JSON.stringify(targets),new Date().toISOString());
    }

    live(session: Session, turnId: string): string[] {
        const store = this.store;
        const existing = store.row(`SELECT uploadTargets,connectionId,json_extract(uploadTargets,'$[0].waiting') AS waiting
            FROM local_turn_state WHERE conversationId=?`,turnId);
        const log = (reason: string) => this.report(reason,{sessionId:session.id,turnId});
        if (!existing?.uploadTargets || existing.waiting) {
            const scope = store.memory.get(session.objectId);
            if (store.revokedSession(session.agentType,session.nativeSessionId)) log('session_revoked');
            else if (!scope) log(session.agentType === 'codex-cli' ? store.codexProjects.missingReason(session.nativeSessionId) : 'project_unresolved');
            else if (!scope.spaceIds.length) log(store.binding(scope.id)?.status === 'creating' ? 'space_creating' : 'space_unbound');
            else if (!store.matchesConnection(scope.connectionId)) log('connection_changed');
            else if (!store.memory.configured(session.agentType)) log('agent_disconnected');
            else {
                let issue: string | undefined;
                try {
                    if (store.memory.forSession(session)?.id !== scope.id)
                        issue = store.directoryIssue(scope.projectId) ?? 'session_project_mismatch';
                } catch (error) {
                    if (!(error instanceof DirectoryConflict)) throw error;
                    issue = error.issue;
                }
                if (issue) log(issue);
                if (existing?.waiting) {
                    if (issue) return [];
                    store.db.prepare(`UPDATE local_turn_state SET uploadTargets=(
                        SELECT json_group_array(json_remove(value,'$.waiting')) FROM json_each(uploadTargets))
                        WHERE conversationId=? AND uploadTargets=?`).run(turnId,String(existing.uploadTargets));
                } else {
                    // Only the original capture window (or an explicit creation grant)
                    // can own this live turn. Pre-binding native history stays unclaimed.
                    const first = store.row(`SELECT min(coalesce(json_extract(message,'$.chat_time'),receivedAt)) AS time
                        FROM traces WHERE sessionId=? AND conversationId=?`,session.id,turnId)?.time;
                    const targets = store.rows(`SELECT spaceId,boundAt,coalesce(captureStartsAt,boundAt) AS start
                        FROM bindings WHERE objectId=? AND connectionId=? AND spaceId IS NOT NULL ORDER BY rowid`,
                        scope.id,scope.connectionId).flatMap(row=>{
                        const spaceId = String(row.spaceId);
                        if (typeof first === 'string' && first < String(row.start) && !store.creation.granted(session.id,turnId,spaceId)) return [];
                        if (!store.creation.liveRowsAllowed(session.id,spaceId,scope.baseUrl,[{conversationId:turnId}])) return [];
                        return [{spaceId,boundAt:String(row.boundAt),waiting:issue ? true : undefined}];
                    });
                    if (targets.length) this.claim(turnId,scope.connectionId,targets);
                    else log('outside_capture_window');
                }
            }
        }
        const reserved = this.reserved(session.objectId,turnId);
        if (!reserved.length && existing?.uploadTargets && !existing.waiting) {
            const targets = JSON.parse(String(existing.uploadTargets)) as Destination[];
            if (targets.length && !targets[0]!.history) {
                const binding = store.binding(session.objectId);
                const spaceIds = targets.map(target=>target.spaceId);
                const reason = binding && binding.connectionId !== existing.connectionId ? 'connection_changed'
                    : binding?.spaceIds.some(id=>spaceIds.includes(id)) ? 'binding_generation_changed' : 'binding_removed';
                this.report(reason,{sessionId:session.id,turnId,spaceIds,connectionId:String(existing.connectionId)});
            }
        }
        return reserved;
    }

    reserved(scopeId: string, turnId: string) {
        return this.store.rows(`SELECT b.spaceId FROM local_turn_state l JOIN json_each(l.uploadTargets) j
            JOIN bindings b ON b.objectId=? AND b.connectionId=l.connectionId
            AND b.spaceId=json_extract(j.value,'$.spaceId') AND b.boundAt=json_extract(j.value,'$.boundAt')
            WHERE l.conversationId=? AND json_extract(j.value,'$.history') IS NULL
              AND json_extract(j.value,'$.waiting') IS NULL ORDER BY j.key`,scopeId,turnId)
            .map(row=>String(row.spaceId));
    }

    history(turnId:string, connectionId:string, spaceId:string, boundAt:string) {
        this.claim(turnId,connectionId,[{spaceId,boundAt,history:true}]);
        return !!this.store.row(`SELECT 1 FROM local_turn_state l JOIN json_each(l.uploadTargets) j
            WHERE l.conversationId=? AND l.connectionId=? AND json_extract(j.value,'$.spaceId')=?
              AND json_extract(j.value,'$.history')=1`,turnId,connectionId,spaceId);
    }

    // Frozen work is checked against authorization, never a fresh filesystem lookup.
    authorized(session: Session, objectId: string, batchId:string) {
        const scope = this.store.memory.get(objectId);
        if (!scope || scope.agentType !== session.agentType
            || !this.store.memory.configured(session.agentType) || !this.store.matchesConnection(scope.connectionId)
            || this.store.revokedSession(session.agentType,session.nativeSessionId)) return;
        if (session.agentType === 'antigravity-app' && this.store.memory.forSession(session)?.id !== objectId) return;
        // A moved session may still own pending batches. Require evidence for every
        // turn, including split batches and temporary history bodies.
        if (session.objectId !== objectId && !this.store.row(`WITH members(id) AS (
            SELECT conversationId FROM batches WHERE id=? AND conversationId IS NOT NULL
            UNION SELECT t.conversationId FROM batch_traces bt JOIN traces t ON t.id=bt.traceId WHERE bt.batchId=?
            UNION SELECT turnId FROM history_receipts WHERE batchId=?
        ) SELECT count(*) n FROM members m LEFT JOIN turns u ON u.id=m.id
          HAVING count(*)>0 AND count(*)=count(*) FILTER(WHERE u.sessionId=? AND u.scopeId=?)`,
            batchId,batchId,batchId,session.id,objectId)) return;
        return scope;
    }
}
