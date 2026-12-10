import { internalId } from './internal-ids.ts';
import { connectionError } from '../config/config.ts';
import { messageRequest } from '../cloud/upload.ts';
import { uploadTokens, splitUploadRows, splitRejectedUpload, pendingUploadRows, restoreUploadFragments, uploadFragment } from '../cloud/upload-capacity.ts';
import { uploadMessages } from '../adapters/_shared/message-content.ts';
import { randomUUID } from 'node:crypto';
import { chmodSync } from 'node:fs';
import { isDeepStrictEqual } from 'node:util';
import { object } from '../adapters/_shared/transcript.ts';
import type { Message } from '../adapters/types.ts';
import type { Store, Batch } from './store.ts';
import { isTraceControl } from '../adapters/_shared/bind-records.ts';
import { orderCursorTraces } from '../adapters/cursor-cli/source.ts';

type Row = Record<string, any>;
const retentionMs = 7 * 24 * 60 * 60 * 1000;
export function retryDelay(attempts: number, retryAfterMs = 0): number {
    return Math.max([5000, 15000, 30000, 60000, 300000, 900000][Math.min(Math.max(attempts - 1, 0), 5)]!, retryAfterMs);
}
export type HistoryRecord = { nativeSessionId: string; sourceId: string };

/** One immutable batch body, with independent receipts for each destination. */
export class Deliveries {
    private store: Store;
    constructor(store: Store) {
        this.store = store;
        store.db.exec(`CREATE TABLE IF NOT EXISTS batch_traces(batchId TEXT NOT NULL REFERENCES batches(id),traceId INTEGER NOT NULL REFERENCES traces(id),PRIMARY KEY(batchId,traceId));
CREATE TABLE IF NOT EXISTS batch_deliveries(batchId TEXT NOT NULL REFERENCES batches(id),baseUrl TEXT NOT NULL,spaceId TEXT NOT NULL,kind TEXT NOT NULL,status TEXT NOT NULL,attempts INTEGER NOT NULL DEFAULT 0,taskId TEXT,processingStatus TEXT,error TEXT,PRIMARY KEY(batchId,baseUrl,spaceId));
CREATE INDEX IF NOT EXISTS delivery_trace ON batch_traces(traceId,batchId);`);
        this.migrateConnections();
        this.migrateAcceptance();
        // Import only confirmed legacy targets. No new destination is inferred.
        for (const row of store.rows('SELECT * FROM batches b WHERE uploaded=1 AND NOT EXISTS(SELECT 1 FROM batch_deliveries d WHERE d.batchId=b.id)')) {
            const batch = { ...row, messages: JSON.parse(String(row.messages)), spaceIds: row.spaceIds ? JSON.parse(String(row.spaceIds)) : [], uploaded: true } as Batch;
            if (!batch.spaceIds?.length) continue;
            const baseUrl = store.binding(batch.objectId)?.baseUrl;
            if (!baseUrl) continue;
            this.indexBatch(batch);
            for (const spaceId of batch.spaceIds) store.db.prepare('INSERT OR IGNORE INTO batch_deliveries(batchId,baseUrl,spaceId,kind,status,attempts,taskId,processingStatus,error,connectionId) VALUES(?,?,?,?,?,?,?,?,?,?)')
                .run(batch.id, baseUrl, spaceId, 'live', batch.status, batch.attempts, batch.taskId, batch.processingStatus, batch.error, this.store.binding(batch.objectId)!.connectionId);
        }
        this.migrateSchedule();
        store.admitsSnapshot = (targets, bytes, replacing) => this.canQueue(targets, bytes, replacing);

        // A process may have exited after cloud acceptance but before saving its receipt.
        for (const delivery of this.store.rows("SELECT * FROM batch_deliveries WHERE status='sending'"))
            this.update(delivery, { status: 'blocked', error: '上传期间服务退出，上传结果不确定；请核验结果后显式补传' });
        for (const delivery of this.store.rows("SELECT * FROM batch_deliveries WHERE status='accepted' AND NULLIF(TRIM(taskId),'') IS NULL"))
            this.update(delivery, { status: 'processing-failed', error: '已接收的上传缺少有效 task_id，无法查询处理结果；保留接收记录以避免重复上传' });
        this.settleAccepted();
    }
    private migrateConnections() {
        if (this.store.rows('PRAGMA table_info(batch_deliveries)').some(column => column.name === 'connectionId')) return;
        const path = this.store.row('PRAGMA database_list')?.file;
        if (path && this.store.row('SELECT 1 FROM batch_deliveries LIMIT 1')) {
            const backup = `${path}.before-delivery-connections-${Date.now()}.sqlite`;
            this.store.db.prepare('VACUUM INTO ?').run(backup); chmodSync(backup, 0o600);
        }
        this.store.db.exec('BEGIN');
        try {
            this.store.db.exec("CREATE TABLE batch_deliveries_connection(batchId TEXT NOT NULL REFERENCES batches(id),baseUrl TEXT NOT NULL,connectionId TEXT NOT NULL,spaceId TEXT NOT NULL,kind TEXT NOT NULL,status TEXT NOT NULL,attempts INTEGER NOT NULL DEFAULT 0,taskId TEXT,processingStatus TEXT,error TEXT,userId TEXT,memoryIds TEXT,PRIMARY KEY(batchId,connectionId,spaceId))");
            for (const row of this.store.rows('SELECT * FROM batch_deliveries')) {
                const connectionId = internalId('connection', JSON.stringify(['engineering', String(row.baseUrl).replace(/\/+$/, ''), '']));
                this.store.db.prepare('INSERT INTO batch_deliveries_connection(batchId,baseUrl,connectionId,spaceId,kind,status,attempts,taskId,processingStatus,error,userId) VALUES(?,?,?,?,?,?,?,?,?,?,?)')
                    .run(String(row.batchId), String(row.baseUrl), connectionId, String(row.spaceId), String(row.kind), String(row.status), Number(row.attempts), row.taskId === null ? null : String(row.taskId), row.processingStatus === null ? null : String(row.processingStatus), row.error === null ? null : String(row.error), this.store.config?.value.userId ?? null);
            }
            this.store.db.exec('DROP TABLE batch_deliveries; ALTER TABLE batch_deliveries_connection RENAME TO batch_deliveries; COMMIT');
        } catch (error) { this.store.db.exec('ROLLBACK'); throw error; }
    }
    private migrateAcceptance() {
        if (this.store.rows('PRAGMA table_info(batch_deliveries)').some(column => column.name === 'acceptanceUnknown')) return;
        // Old cancellations and expirations lost the previous state, including whether a send was in flight.
        this.store.db.exec('BEGIN');
        try {
            this.store.db.exec(`ALTER TABLE batch_deliveries ADD COLUMN acceptanceUnknown INTEGER NOT NULL DEFAULT 0;
                UPDATE batch_deliveries SET acceptanceUnknown=1
                WHERE status='sending' OR (attempts>0 AND status IN ('cancelled','expired','blocked'));
                COMMIT`);
        } catch (error) { this.store.db.exec('ROLLBACK'); throw error; }
    }
    private migrateSchedule() {
        const columns = this.store.rows('PRAGMA table_info(batch_deliveries)');
        if (!columns.some(column => column.name === 'enqueuedAt')) {
            const path = this.store.row('PRAGMA database_list')?.file;
            if (path && this.store.row('SELECT 1 FROM batch_deliveries LIMIT 1')) {
                const backup = `${path}.before-delivery-schedule-${Date.now()}.sqlite`;
                this.store.db.prepare('VACUUM INTO ?').run(backup); chmodSync(backup, 0o600);
            }
            this.store.db.exec('BEGIN');
            try {
                this.store.db.exec('ALTER TABLE batch_deliveries ADD COLUMN enqueuedAt INTEGER NOT NULL DEFAULT 0; ALTER TABLE batch_deliveries ADD COLUMN nextRunAt INTEGER NOT NULL DEFAULT 0');
                // Give legacy tasks one persisted migration timestamp without reviving terminal failures.
                this.store.db.prepare('UPDATE batch_deliveries SET enqueuedAt=?').run(Date.now());
                this.store.db.exec('COMMIT');
            } catch (error) { this.store.db.exec('ROLLBACK'); throw error; }
        }
        this.store.db.exec('CREATE INDEX IF NOT EXISTS delivery_due ON batch_deliveries(status,nextRunAt,enqueuedAt); CREATE INDEX IF NOT EXISTS delivery_expiry ON batch_deliveries(status,enqueuedAt)');
    }
    private sourceRows(batch: Batch): Row[] {
        return this.store.rows(`SELECT t.*,s.nativeSessionId,m.sourceId AS canonicalSourceId,m.originSessionId,m.nativeTurnId,m.sourceOrdinal FROM traces t JOIN sessions s ON s.id=t.sessionId
LEFT JOIN codex_event_meta m ON m.traceId=t.id WHERE t.sessionId=? AND (t.batchId=? OR t.conversationId=? OR EXISTS(SELECT 1 FROM batch_traces bt WHERE bt.batchId=? AND bt.traceId=t.id)
OR t.conversationId IN (SELECT related.conversationId FROM traces related WHERE related.batchId=? OR EXISTS(SELECT 1 FROM batch_traces bt WHERE bt.batchId=? AND bt.traceId=related.id)))
ORDER BY COALESCE(CASE WHEN m.traceId IS NOT NULL THEN json_extract(t.message,'$.chat_time') END,t.createdAt),m.sourceOrdinal,t.id`, batch.sessionId, batch.id, batch.conversationId, batch.id, batch.id, batch.id) as Row[];
    }
    private rowsForBatch(batch: Batch): Row[] {
        const rows = this.sourceRows(batch).filter(row => !isTraceControl({ sourceId: String(row.sourceId), raw: JSON.parse(String(row.raw)), message: JSON.parse(String(row.message)) }));
        const filtered = this.store.uploadTraces(batch.sessionId, rows.map((row): Row => ({ ...row, message: JSON.parse(row.message), sourceId: row.canonicalSourceId ?? row.sourceId })));
        const used = this.matchMessages(filtered, batch.messages, true);
        const indices = new Map<number, number[]>();
        filtered.forEach((row, index) => { const id = Number(row.id); indices.set(id, [...indices.get(id) ?? [], index]); });
        // Index partial projections too; coverage combines receipts across batches.
        // Proven duplicate wrappers remain indexed without entering the body.
        return orderCursorTraces(rows.filter(row => !indices.has(Number(row.id)) || indices.get(Number(row.id))!.some(index => used.has(index))));
    }
    private matchMessages(rows: Row[], messages: Message[], identifySource = false) {
        const used = new Map<number, Message>();
        for (const message of [...restoreUploadFragments(messages), ...messages.filter(message => uploadFragment(message))]
            .flatMap(message => uploadFragment(message) ? [message] : uploadMessages(message))) {
            const frozen = { ...message };
            if (typeof frozen.chat_time === 'string' && Number.isFinite(Date.parse(frozen.chat_time))) frozen.chat_time = new Date(frozen.chat_time).toISOString();
            let at = rows.findIndex((row, index) => {
                if (used.has(index)) return false;
                const candidate = { ...row.message };
                const expected = { ...frozen };
                const fragment = uploadFragment(candidate);
                if (fragment && !uploadFragment(expected) && typeof expected.content === 'string') {
                    const { content, ...metadata } = expected;
                    if (isDeepStrictEqual(fragment.source, metadata) && fragment.total === content.length
                        && candidate.content === content.slice(fragment.start, fragment.end)) return true;
                }
                const raw = object(typeof row.raw === 'string' ? JSON.parse(row.raw) : row.raw);
                const originalId = object(raw.message).id ?? object(object(raw.payload).item).id;
                // A receipt stays attached to the same source occurrence when a
                // legacy source ID was mistaken for its transport message ID.
                if (candidate.id !== expected.id && typeof originalId === 'string'
                    && (expected.id === originalId || typeof expected.id === 'string' && expected.id.startsWith(`${originalId}:part:`))) {
                    delete candidate.id; delete expected.id;
                }
                // Old accepted snapshots omitted business metadata. Compare only
                // fields actually present in that request, preserving occurrence order.
                for (const key of ['id', 'chat_time', 'role_id', 'role_name']) if (!(key in frozen)) delete candidate[key];
                return isDeepStrictEqual(candidate, expected);
            });
            // A corrected trace can still own an older frozen message. Only retention
            // uses identity alone; delivery coverage always compares the actual body.
            if (at < 0 && identifySource && typeof frozen.id === 'string') {
                const matches = rows.flatMap((row, index) => row.message.id === (uploadFragment(frozen)?.source.id ?? frozen.id) ? [index] : []);
                if (matches.length === 1 && !used.has(matches[0]!)) at = matches[0]!;
            }
            if (at >= 0) used.set(at, message);
        }
        return used;
    }
    private indexBatch(batch: Batch, rows?: Row[]) {
        if (this.store.row('SELECT 1 FROM batch_traces WHERE batchId=? LIMIT 1', batch.id)) return;
        for (const row of rows ?? this.rowsForBatch(batch)) this.store.db.prepare('INSERT OR IGNORE INTO batch_traces VALUES(?,?)').run(batch.id, Number(row.id));
    }
    private projections(scopeId: string) {
        const rows = this.store.rows(`SELECT t.id,t.sessionId,t.conversationId,t.message,t.raw,s.nativeSessionId,
            coalesce(alias.originalValue,m.sourceId,t.sourceId) AS uploadSource,m.originSessionId,m.nativeTurnId
            FROM traces t JOIN sessions s ON s.id=t.sessionId LEFT JOIN codex_event_meta m ON m.traceId=t.id
            LEFT JOIN internal_id_values alias ON alias.kind='source' AND alias.key=coalesce(m.sourceId,t.sourceId)
            WHERE s.objectId=? ORDER BY t.id`, scopeId);
        const grouped = new Map<number, Row[]>();
        for (const row of this.store.uploadTraces(String(rows[0]?.sessionId ?? ''), rows.map((row): Row => ({
            ...row, message: JSON.parse(String(row.message)), raw: JSON.parse(String(row.raw)), sourceId: row.uploadSource,
        })))) {
            const id = Number(row.id), group = grouped.get(id) ?? []; group.push(row); grouped.set(id, group);
        }
        return grouped;
    }
    private receiptMessages(traceId: number, baseUrl: string, spaceId: string, includeQueued: boolean, acceptedOnly = false): Message[] {
        const states = ['accepted', 'completed', ...acceptedOnly ? [] : ['processing-failed'], ...includeQueued ? ['pending', 'sending'] : []];
        const batches = this.store.rows(`SELECT b.messages FROM batch_traces t JOIN batch_deliveries d ON d.batchId=t.batchId JOIN batches b ON b.id=t.batchId
WHERE t.traceId=? AND d.baseUrl=? AND d.connectionId=(SELECT connectionId FROM bindings WHERE objectId=b.objectId LIMIT 1) AND d.spaceId=? AND d.status IN (${states.map(() => '?').join(',')})`, traceId, baseUrl, spaceId, ...states);
        return batches.flatMap(row => JSON.parse(String(row.messages)));
    }
    private liveReservations(traceId: number, baseUrl: string, spaceId: string, connectionId: string): Message[] {
        const held = this.store.rows(`SELECT b.messages FROM batch_traces t JOIN batch_deliveries d ON d.batchId=t.batchId JOIN batches b ON b.id=d.batchId
            WHERE t.traceId=? AND d.connectionId=? AND d.spaceId=? AND (d.status='expired' OR d.acceptanceUnknown=1)`, traceId, connectionId, spaceId);
        return [...this.receiptMessages(traceId, baseUrl, spaceId, true), ...held.flatMap(row => JSON.parse(String(row.messages)))];
    }
    request(sessionId: string, spaceId: string, messages: Message[], userId = this.store.config?.value.userId ?? '') {
        return messageRequest(userId, this.store.session(sessionId)!, spaceId, messages);
    }
    private fits(sessionId: string, spaceId: string, messages: Message[]) {
        return uploadTokens(messages) <= this.store.uploadMaxTokens;
    }
    private time(row: Row): string {
        const message = typeof row.message === 'string' ? JSON.parse(row.message) : row.message;
        return message?.chat_time ?? String(row.createdAt);
    }
    /** Check the whole source turn even when this destination received only a subset of its traces. */
    private overlapsUploadPause(batch: Batch, rows: Row[]) {
        const pauses = this.store.config?.value.uploadPauses;
        if (!pauses?.length) return false;
        const overlaps = (first: number, last: number) =>
            pauses.some(({ start, end }) => last >= start && (end === undefined || first < end));
        const turns = new Set(rows.map(row => row.conversationId).filter(Boolean));
        if (batch.conversationId) turns.add(batch.conversationId);
        for (const id of turns) {
            const turn = this.store.row('SELECT createdAt,completedAt FROM turns WHERE id=?', id);
            if (!turn) return true;
            let first = Date.parse(String(turn.createdAt));
            let last = Date.parse(String(turn.completedAt ?? turn.createdAt));
            const sources = this.store.rows(`SELECT createdAt,message FROM traces WHERE sessionId=? AND conversationId=?`, batch.sessionId, id);
            for (const source of sources) {
                const time = Date.parse(this.time(source));
                first = Math.min(first, time);
                last = Math.max(last, time);
            }
            if (!Number.isFinite(first) || !Number.isFinite(last) || overlaps(first, last)) return true;
        }
        return rows.some(row => {
            if (row.conversationId) return false;
            const time = Date.parse(this.time(row));
            return !Number.isFinite(time) || overlaps(time, time);
        });
    }
    queueUsage(replacing?: string) {
        // Before live fan-out the snapshot reserves its target count. Once receipts exist
        // use only active receipts, and count the immutable batch body exactly once.
        // Legacy snapshots with NULL targets have no reservation; admit them lazily in queueLive.
        const usage = this.store.row(`WITH active AS (
            SELECT batchId, COUNT(*) n FROM batch_deliveries WHERE status IN ('pending','sending') GROUP BY batchId
        ), queued AS (
            SELECT b.id, active.n, octet_length(b.messages) bytes FROM active JOIN batches b ON b.id=active.batchId
            UNION ALL SELECT b.id, json_array_length(b.spaceIds), octet_length(b.messages)
                FROM batches b WHERE b.status='pending' AND json_array_length(b.spaceIds)>0 AND NOT EXISTS(SELECT 1 FROM batch_deliveries d WHERE d.batchId=b.id)
        ) SELECT COALESCE(SUM(n),0) n, COALESCE(SUM(bytes),0) bytes FROM queued WHERE id IS NOT ?`, replacing ?? null)!;
        return { targets: Number(usage.n), bytes: Number(usage.bytes) };
    }
    canQueue(targets = 1, bytes = 1, replacing?: string) {
        const usage = this.queueUsage(replacing);
        return usage.targets + targets <= 10_000 && usage.bytes + bytes <= 512 * 1024 * 1024;
    }
    queueLive() {
        for (const batch of this.store.liveCandidates('blocked')) {
            if (!batch.attempts && !batch.uploaded && batch.error === '整轮轨迹超出保守上传容量；完整内容已保留'
                && this.store.matchesConnection(batch.connectionId)
                && !this.store.row("SELECT 1 FROM batch_deliveries WHERE batchId=? AND kind='history'", batch.id)) {
                this.store.updateBatch(batch.id, { status: 'pending', error: null });
                this.store.db.prepare("UPDATE batch_deliveries SET status='pending',error=NULL WHERE batchId=? AND kind='live' AND status='blocked' AND attempts=0 AND acceptanceUnknown=0")
                    .run(batch.id);
            }
        }
        if (this.canQueue()) {
            for (const batch of this.store.liveCandidates('deferred')) {
                if (!this.store.matchesConnection(batch.connectionId)) continue;
                if (!batch.spaceIds?.length) { this.store.updateBatch(batch.id, { status: 'cancelled' }); continue; }
                if (!this.canQueue(batch.spaceIds.length) || this.store.restoreDeferred(batch) === false) break;
                if (!this.canQueue()) break;
            }
        }
        for (const batch of this.store.liveCandidates('pending')) {
            if (!this.store.matchesConnection(batch.connectionId)) continue;
            const session = this.store.session(batch.sessionId);
            const scope = session && this.store.memory.forSession(session);
            if (this.store.row("SELECT 1 FROM batch_deliveries WHERE batchId=? AND kind='history'", batch.id)) continue;
            if (!scope || batch.connectionId !== scope.connectionId || batch.conversationId && this.store.creation.turnExcluded(batch.sessionId, batch.conversationId)) {
                if (!this.store.row('SELECT 1 FROM batch_deliveries WHERE batchId=?', batch.id))
                    this.store.updateBatch(batch.id, { status: 'manual' });
                continue;
            }
            const targets = (batch.spaceIds ?? scope.spaceIds).filter(id => scope.spaceIds.includes(id));
            const seen = new Set(this.store.rows('SELECT spaceId FROM batch_deliveries WHERE batchId=? AND connectionId=?',batch.id,scope.connectionId).map(row => String(row.spaceId)));
            if (seen.size && targets.every(id => seen.has(id))) continue;
            const rows = this.rowsForBatch(batch);
            if (this.overlapsUploadPause(batch, rows)) {
                if (!this.store.row('SELECT 1 FROM batch_deliveries WHERE batchId=?', batch.id))
                    this.store.updateBatch(batch.id, { status: 'manual' });
                continue;
            }
            this.indexBatch(batch, rows);
            const projected = this.store.uploadTraces(batch.sessionId, rows.map((row): Row => ({ ...row, message: JSON.parse(row.message), sourceId: row.canonicalSourceId ?? row.sourceId })));
            const claims: { spaceId: string; rows: Row[]; whole: boolean }[] = [];
            for (const spaceId of targets) {
                if (seen.has(spaceId)) continue;
                if (!this.store.creation.liveRowsAllowed(batch.sessionId, spaceId, scope.baseUrl, rows)) continue;
                // A newly attached Space receives old content only after the user asks.
                const binding = this.store.row('SELECT COALESCE(captureStartsAt,boundAt) AS captureStart FROM bindings WHERE objectId=? AND spaceId=?', scope.id, spaceId);
                const eligible = projected.filter(row => this.store.memory.allows(scope.id, this.time(row)) && this.time(row) >= String(binding?.captureStart ?? scope.enabledAt));
                const missing = eligible.filter(row => !this.matchMessages([row], this.liveReservations(Number(row.id), scope.baseUrl, spaceId, scope.connectionId)).size);
                if (!missing.length) continue;
                claims.push({ spaceId, rows: missing, whole: isDeepStrictEqual(missing.map(row => row.message), batch.messages) });
            }
            if (!claims.length) {
                if (!this.store.row('SELECT 1 FROM batch_deliveries WHERE batchId=?', batch.id)) this.store.updateBatch(batch.id, {status:'manual'});
                continue;
            }
            let plans: { spaceId: string; rows: Row[]; original: Batch | undefined }[];
            try {
                plans = claims.flatMap(claim => {
                    const remaining = claim.rows.flatMap(row => pendingUploadRows([{ ...row, message: row.message as Message }], this.liveReservations(Number(row.id), scope.baseUrl, claim.spaceId, scope.connectionId)));
                    const parts = splitUploadRows(remaining, this.store.uploadMaxTokens);
                    return parts.map(rows => ({ spaceId: claim.spaceId, rows,
                        original: claim.whole && parts.length === 1 ? batch : undefined }));
                });
            } catch (error) {
                this.store.updateBatch(batch.id, { status: 'blocked', error: error instanceof Error ? error.message : String(error) });
                continue;
            }
            const whole = plans.some(plan => plan.original);
            const existing = this.store.row("SELECT COUNT(*) n FROM batch_deliveries WHERE batchId=? AND status IN ('pending','sending')", batch.id)!;
            let originalBytes = 0;
            const bytes = plans.reduce((sum, plan) => {
                const size = Buffer.byteLength(JSON.stringify(plan.rows.map(row => row.message)));
                if (plan.original) { if (originalBytes) return sum; originalBytes = size; }
                return sum + size;
            }, 0);
            // All-whole claims already fit the reservation made by liveSnapshot.
            const reserved = !Number(existing.n) && batch.spaceIds && plans.length === claims.length && plans.every(plan => plan.original) && plans.length <= batch.spaceIds.length;
            if (!reserved && !this.canQueue(Number(existing.n) + plans.length, bytes, batch.id)) continue;
            for (const plan of plans)
                this.queue(scope.id, batch.sessionId, scope.baseUrl, plan.spaceId, plan.rows, 'live', plan.original);
            if (!whole && !Number(existing.n)) this.store.updateBatch(batch.id, {status:'manual'});
        }
    }
    private queue(scopeId: string, sessionId: string, baseUrl: string, spaceId: string, rows: Row[], kind: string, original?: Batch) {
        const messages = rows.map(row => row.message), payload = JSON.stringify(messages);
        if (!messages.length) return undefined;
        const oversized = !this.fits(sessionId, spaceId, messages);
        const error = oversized ? '整轮轨迹超出保守上传容量；完整内容已保留' : null;
        const batchId = original?.id ?? randomUUID();
        if (!original) this.store.db.prepare('INSERT INTO batches(id,sessionId,objectId,messages,status,error,createdAt) VALUES(?,?,?,?,?,?,?)')
            .run(batchId, sessionId, scopeId, payload, error ? 'blocked' : 'pending', error, new Date().toISOString());
        else this.store.db.prepare('UPDATE batches SET messages=?,status=?,error=? WHERE id=? AND attempts=0 AND uploaded=0')
            .run(payload, error ? 'blocked' : 'pending', error, batchId);
        for (const row of rows) this.store.db.prepare('INSERT OR IGNORE INTO batch_traces VALUES(?,?)').run(batchId, Number(row.id));
        this.store.db.prepare('INSERT OR IGNORE INTO batch_deliveries(batchId,baseUrl,spaceId,kind,status,error,connectionId,enqueuedAt,nextRunAt) VALUES(?,?,?,?,?,?,?,?,?)')
            .run(batchId, baseUrl, spaceId, kind, error ? 'blocked' : 'pending', error, this.store.memory.get(scopeId)!.connectionId, Date.now(), Date.now());
        return batchId;
    }
    *historyBatches(scopeId: string, targets: string[], catalog: HistoryRecord[]) {
        const scope = this.store.memory.get(scopeId);
        if (!scope?.spaceIds.length || !this.store.matchesConnection(scope.connectionId)) return;
        const bindings = new Map(targets.map(id => [id, this.store.row('SELECT boundAt FROM bindings WHERE objectId=? AND spaceId=? AND baseUrl=?', scopeId, id, scope.baseUrl)?.boundAt]));
        const keyFor = (nativeSessionId: string, sourceId: string) => sourceId.startsWith('codex:v2:') ? sourceId : JSON.stringify([nativeSessionId, sourceId]);
        const wanted = new Set(catalog.map(row => keyFor(row.nativeSessionId, row.sourceId)));
        const rows = this.store.rows(`SELECT t.*,s.nativeSessionId,m.sourceId AS canonicalSourceId,m.originSessionId,m.nativeTurnId,m.sourceOrdinal FROM traces t JOIN sessions s ON s.id=t.sessionId
LEFT JOIN codex_event_meta m ON m.traceId=t.id WHERE s.objectId=?
ORDER BY COALESCE(json_extract(t.message,'$.chat_time'),t.createdAt),m.sourceOrdinal,t.id`, scopeId) as Row[];
        const groups = new Map<string, Row[]>();
        const selected = new Set<number>();
        for (const row of rows) {
            if (row.conversationId && this.store.creation.turnExcluded(String(row.sessionId), String(row.conversationId))) continue;
            if (wanted.has(keyFor(String(row.nativeSessionId), String(row.sourceId)))) selected.add(Number(row.id));
            const group = groups.get(String(row.sessionId)) ?? []; group.push(row); groups.set(String(row.sessionId), group);
        }
        const ordered = [...groups.values()].filter(group => group.some(row => selected.has(Number(row.id)))).sort((a, b) => this.time(a[0]!).localeCompare(this.time(b[0]!)) || String(a[0]!.sessionId).localeCompare(String(b[0]!.sessionId)));
        for (const group of ordered) {
            const sessionId = String(group[0]!.sessionId);
            // Retire only never-sent capacity failures. Their full local messages remain available.
            for (const old of this.store.rows("SELECT id FROM batches WHERE sessionId=? AND attempts=0 AND uploaded=0 AND status='blocked' AND error='整轮轨迹超出保守上传容量；完整内容已保留'", sessionId)) {
                this.store.db.prepare("UPDATE batch_deliveries SET status='cancelled',error=NULL WHERE batchId=? AND attempts=0 AND status='blocked'").run(String(old.id));
                this.store.updateBatch(String(old.id), {status:'cancelled',error:null});
            }
            const projected = this.store.uploadTraces(sessionId, orderCursorTraces(group.map((row): Row => ({ ...row, message: JSON.parse(row.message), sourceId: row.canonicalSourceId ?? row.sourceId })))).filter(row => selected.has(Number(row.id)));
            for (const spaceId of targets) {
                yield* this.packHistory(scopeId, sessionId, spaceId, bindings.get(spaceId), [projected]);
            }
        }
    }

    /** The manifest already fixes the owner, turn order and source positions. Keep at most one
     * turn of source bodies plus the current outgoing batch in the automatic upload path. */
    *sessionHistoryBatches(scopeId: string, spaceId: string, nativeSessionId: string, catalog: Iterable<HistoryRecord>) {
        const scope = this.store.memory.get(scopeId);
        if (!scope?.spaceIds.includes(spaceId) || !this.store.matchesConnection(scope.connectionId)) return;
        const owner = this.store.row('SELECT id FROM sessions WHERE objectId=? AND nativeSessionId=?', scopeId, nativeSessionId);
        if (!owner) {
            for (const record of catalog) {
                if (!this.store.isExpiredSource(scope.agentType, record.nativeSessionId, record.sourceId)) throw new Error('所选历史会话缺少本地轨迹');
            }
            return;
        }
        const binding = this.store.row('SELECT boundAt FROM bindings WHERE objectId=? AND connectionId=? AND spaceId=?',
            scopeId, scope.connectionId, spaceId);
        if (binding) yield* this.packHistory(scopeId, String(owner.id), spaceId, binding.boundAt,
            this.selectedTurnMessages(String(owner.id), nativeSessionId, catalog, String(binding.boundAt)), true);
    }

    private historicalTurnAllowed(sessionId: string, turnId: string, cutoff: string) {
        const turn = this.store.row(`SELECT u.completedAt,r.captureStatus FROM turns u
            LEFT JOIN codex_rounds r ON r.conversationId=u.id WHERE u.id=? AND u.sessionId=?`,turnId,sessionId);
        return !!turn && (!turn.captureStatus || turn.captureStatus === 'complete')
            && Date.parse(String(turn.completedAt)) <= Date.parse(cutoff)
            && !this.store.creation.turnExcluded(sessionId,turnId);
    }
    private *selectedTurnMessages(sessionId: string, nativeSessionId: string, catalog: Iterable<HistoryRecord>, cutoff: string) {
        const trace = this.store.db.prepare(`SELECT t.*,m.sourceId AS canonicalSourceId,m.originSessionId,m.nativeTurnId
            FROM traces t LEFT JOIN codex_event_meta m ON m.traceId=t.id WHERE t.sessionId=? AND t.sourceId=source_key(?)`);
        const agentType = this.store.session(sessionId)!.agentType;
        let turn: Row[] = [];
        const project = () => {
            if (!this.historicalTurnAllowed(sessionId,String(turn[0]!.conversationId),cutoff)) return [];
            const messages = this.store.uploadTraces(sessionId, turn);
            if (messages.some(row => typeof row.message.chat_time !== 'string' || !Number.isFinite(Date.parse(row.message.chat_time))))
                throw new Error('所选历史轮次缺少可确认的原始消息时间');
            return messages;
        };
        for (const record of catalog) {
            const row = trace.get(sessionId, record.sourceId) as Row | undefined;
            if (!row && this.store.isExpiredSource(agentType, record.nativeSessionId, record.sourceId)) continue;
            if (!row || !row.conversationId || (record.nativeSessionId !== nativeSessionId && record.nativeSessionId !== row.originSessionId))
                throw new Error('所选历史消息的会话或轮次已变化');
            if (turn.length && turn[0]!.conversationId !== row.conversationId) {
                yield project();
                turn = [];
            }
            turn.push({ ...row, nativeSessionId, sourceId: this.store.nativeSourceId(String(row.canonicalSourceId ?? row.sourceId)), message: JSON.parse(row.message) });
        }
        if (turn.length) yield project();
    }

    private *packHistory(scopeId: string, sessionId: string, spaceId: string, boundAt: unknown, groups: Iterable<Row[]>, automatic = false) {
        const scope = this.store.memory.get(scopeId);
        if (!scope || !this.store.matchesConnection(scope.connectionId)) return;
        const validBinding = () => typeof boundAt === 'string' && this.store.matchesConnection(scope.connectionId)
            && this.store.row('SELECT boundAt FROM bindings WHERE objectId=? AND connectionId=? AND spaceId=?', scopeId, scope.connectionId, spaceId)?.boundAt === boundAt;
        const needsUpload = (row: Row) => {
            if (this.matchMessages([row], this.receiptMessages(Number(row.id),scope.baseUrl,spaceId,true)).size) return false;
            if (automatic && this.store.row(`SELECT 1 FROM batch_traces t JOIN batch_deliveries d ON d.batchId=t.batchId
                WHERE t.traceId=? AND d.connectionId=? AND d.spaceId=? AND d.acceptanceUnknown=1 LIMIT 1`,
                Number(row.id),scope.connectionId,spaceId)) throw new Error('此 Space 已有上传结果未确认的轨迹，请核对后手动补传');
            return true;
        };
        let batch: Row[] = [];
        let sliceStart = performance.now();
        let firstGroup = true;
        for (const projected of groups) {
            // Yield between turns when scanning a long manifest of already-covered or short turns.
            if (!firstGroup && performance.now() - sliceStart >= 16) {
                yield 0;
                sliceStart = performance.now();
            }
            firstGroup = false;
            if (!validBinding()) return;
            const pending = projected.filter(needsUpload).flatMap(row =>
                pendingUploadRows([{ ...row, message: row.message as Message }], this.receiptMessages(Number(row.id), scope.baseUrl, spaceId, true)));
            for (const part of splitUploadRows(pending, this.store.uploadMaxTokens)) {
                if (!validBinding()) return;
                if (batch.length && !this.fits(sessionId, spaceId, [...batch, ...part].map(row => row.message))) {
                    yield* this.queueHistoryPart(scopeId, sessionId, scope.baseUrl, spaceId, batch, validBinding, needsUpload);
                    batch = [];
                }
                batch.push(...part);
            }
        }
        if (batch.length && validBinding()) yield* this.queueHistoryPart(scopeId, sessionId, scope.baseUrl, spaceId, batch, validBinding, needsUpload);
    }
    queueHistory(scopeId: string, targets: string[], catalog: HistoryRecord[]) {
        for (const result of this.historyBatches(scopeId, targets, catalog)) if (typeof result === 'number') return false;
        return true;
    }
    private *queueHistoryPart(scopeId: string, sessionId: string, baseUrl: string, spaceId: string, rows: Row[],
        validBinding: () => boolean, needsUpload: (row: Row) => boolean): Generator<string | number> {
        let payload: string;
        while (true) {
            if (!validBinding()) return;
            // Live or manual work can cover buffered rows while any preceding batch is in flight.
            const exists = this.store.db.prepare('SELECT 1 FROM traces WHERE id=?');
            rows = rows.filter(row => exists.get(Number(row.id)) && needsUpload(row));
            if (!rows.length) return;
            payload = JSON.stringify(rows.map(row => row.message));
            const bytes = Buffer.byteLength(payload);
            if (this.canQueue(1,bytes)) break;
            yield bytes;
        }
        const error = null;
        const id = randomUUID(), status = 'pending';
        this.store.db.exec('SAVEPOINT history_part');
        try {
            this.store.db.prepare('INSERT INTO batches(id,sessionId,objectId,messages,status,error,createdAt) VALUES(?,?,?,?,?,?,?)').run(id,sessionId,scopeId,payload,status,error,new Date().toISOString());
            for (const row of rows) this.store.db.prepare('INSERT OR IGNORE INTO batch_traces VALUES(?,?)').run(id,Number(row.id));
            this.store.db.prepare('INSERT INTO batch_deliveries(batchId,baseUrl,spaceId,kind,status,error,connectionId,enqueuedAt,nextRunAt) VALUES(?,?,?,?,?,?,?,?,?)').run(id,baseUrl,spaceId,'history',status,error,this.store.memory.get(scopeId)!.connectionId,Date.now(),Date.now());
            this.store.db.exec('RELEASE history_part');
        } catch (error) { this.store.db.exec('ROLLBACK TO history_part; RELEASE history_part'); throw error; }
        yield id;
    }
    historyPending(scopeId: string, catalog: HistoryRecord[]) {
        const scope = this.store.memory.get(scopeId);
        if (!scope?.spaceIds.length) return 0;
        if (!catalog.length) return 0;
        const projections = this.projections(scopeId);
        // Keep one decoded body per batch, even when many traces share its receipt.
        const receipts = new Map<string, Map<number, Message[][]>>();
        const batches = this.store.rows(`SELECT d.spaceId,b.messages,json_group_array(bt.traceId) AS traceIds
            FROM batch_deliveries d JOIN batches b ON b.id=d.batchId JOIN batch_traces bt ON bt.batchId=b.id
            JOIN traces t ON t.id=bt.traceId JOIN sessions s ON s.id=t.sessionId
            WHERE s.objectId=? AND d.baseUrl=? AND d.spaceId IN (SELECT value FROM json_each(?))
            AND d.connectionId=(SELECT connectionId FROM bindings WHERE objectId=b.objectId LIMIT 1)
            AND d.status IN ('accepted','completed','processing-failed') GROUP BY b.id,d.spaceId`,
            scopeId, scope.baseUrl, JSON.stringify(scope.spaceIds));
        for (const batch of batches) {
            const space = String(batch.spaceId);
            if (!receipts.has(space)) receipts.set(space, new Map());
            const byTrace = receipts.get(space)!;
            const messages = JSON.parse(String(batch.messages)) as Message[];
            for (const id of JSON.parse(String(batch.traceIds)) as number[]) {
                if (!byTrace.has(id)) byTrace.set(id, []);
                byTrace.get(id)!.push(messages);
            }
        }
        const traces = new Map<string, Row>();
        for (const row of this.store.rows(`SELECT t.id,t.sourceId AS storedKey,t.sessionId,t.conversationId,s.nativeSessionId
            FROM traces t JOIN sessions s ON s.id=t.sessionId WHERE s.objectId=?`, scopeId)) {
            const key = String(row.storedKey);
            traces.set(key.startsWith('codex:v2:') ? key : JSON.stringify([row.nativeSessionId,key]), row);
        }
        const exclusions = new Map<string, boolean>();
        const seen = new Set<string>();
        let count = 0;
        for (const item of catalog) {
            const source = internalId('source', item.sourceId);
            const key = item.sourceId.startsWith('codex:v2:') ? source : JSON.stringify([item.nativeSessionId,source]);
            if (seen.has(key)) continue;
            seen.add(key);
            const trace = traces.get(key);
            if (!trace) {
                if (!this.store.isExpiredSource(scope.agentType,item.nativeSessionId,item.sourceId)) count++;
                continue;
            }
            if (trace.conversationId) {
                const turn = String(trace.conversationId);
                if (!exclusions.has(turn)) exclusions.set(turn,this.store.creation.turnExcluded(String(trace.sessionId),turn));
                if (exclusions.get(turn)) continue;
            }
            const id = Number(trace.id), projected = projections.get(id);
            if (projected?.length && scope.spaceIds.some(space => {
                const bodies = receipts.get(space)?.get(id);
                return !bodies || this.matchMessages(projected,bodies.flat()).size !== projected.length;
            })) count++;
        }
        return count;
    }
    historyRunning(scopeId: string) {
        const scope = this.store.memory.get(scopeId);
        if (!scope?.spaceIds.length) return false;
        return this.store.rows(`SELECT d.spaceId FROM batch_deliveries d JOIN batches b ON b.id=d.batchId WHERE b.objectId=? AND d.connectionId=? AND d.kind='history' AND d.status IN ('pending','sending')`, scopeId, scope.connectionId)
            .some(row => scope.spaceIds.includes(String(row.spaceId)));
    }
    historyError(scopeId: string, sinceBatchId?: string): string | undefined {
        // Repacking an unsent batch creates newer replacement rows. Include
        // those failures, while excluding failures from an earlier upload.
        const failed = this.store.rows(`SELECT d.* FROM batch_deliveries d JOIN batches b ON b.id=d.batchId
JOIN bindings binding ON binding.objectId=b.objectId AND binding.connectionId=d.connectionId AND binding.spaceId=d.spaceId
WHERE b.objectId=? AND d.kind='history' AND d.status IN ('failed','blocked','processing-failed','expired') AND (? IS NULL OR b.rowid >= (SELECT rowid FROM batches WHERE id=?)) ORDER BY b.createdAt DESC`, scopeId, sinceBatchId ?? null, sinceBatchId ?? null);
        const projections = failed.length ? this.projections(scopeId) : new Map<number, Row[]>();
        for (const delivery of failed) {
            const rows = this.store.rows('SELECT traceId FROM batch_traces WHERE batchId=?', String(delivery.batchId));
            if (rows.every(row => {
                const id = Number(row.traceId), projected = projections.get(id);
                return !projected?.length || this.matchMessages(projected,this.receiptMessages(id,String(delivery.baseUrl),String(delivery.spaceId),true,true)).size === projected.length;
            })) continue;
            return `${delivery.spaceId}：${delivery.error || (delivery.status === 'processing-failed' ? '云端处理失败' : '发送失败')}`;
        }
        return undefined;
    }
    /** Runs in the same transaction as trace deletion, while source projections can still be matched. */
    expireTraces(ids: number[]) {
        if (!ids.length) return;
        const expired = new Set(ids), keys = JSON.stringify(ids);
        const affected = this.store.rows(`WITH expired AS (SELECT t.id,t.sessionId,t.conversationId,t.batchId FROM json_each(?) e JOIN traces t ON t.id=e.value)
            SELECT b.id FROM expired t JOIN batches b ON b.conversationId=t.conversationId AND b.sessionId=t.sessionId
            UNION SELECT batchId FROM expired WHERE batchId IS NOT NULL
            UNION SELECT bt.batchId FROM expired t JOIN batch_traces bt ON bt.traceId=t.id`, keys);
        for (const {id} of affected) {
            const row = this.store.row('SELECT * FROM batches WHERE id=?', String(id));
            if (!row) continue;
            const batch = { ...row, messages: JSON.parse(String(row.messages)) } as Batch;
            const linked = this.store.rows(`SELECT traceId FROM batch_traces WHERE batchId=?
                UNION SELECT id FROM traces WHERE sessionId=? AND (batchId=? OR conversationId=?)`,
                batch.id, batch.sessionId, batch.id, batch.conversationId);
            const surviving = new Set(linked.map(link => Number(link.traceId)).filter(traceId => !expired.has(traceId)));
            const retained: Message[] = [];
            if (surviving.size) {
                if (batch.status === 'deferred') continue;
                const sources = this.sourceRows(batch);
                const selected = new Set(linked.map(link => Number(link.traceId)));
                const projected = this.store.uploadTraces(batch.sessionId, sources.map((source): Row => ({
                    ...source, message: JSON.parse(String(source.message)), sourceId: source.canonicalSourceId ?? source.sourceId,
                }))).filter(source => selected.has(Number(source.id)));
                // A split history batch can contain only some projections of a
                // surviving trace. Preserve the occurrences and order actually sent.
                for (const [index, message] of this.matchMessages(projected, batch.messages, true)) {
                    if (surviving.has(Number(projected[index]!.id))) retained.push(message);
                }
                if (retained.length && retained.length === batch.messages.flatMap(uploadMessages).length) continue;
            }
            this.store.db.prepare('UPDATE batches SET messages=? WHERE id=?').run(JSON.stringify(retained), batch.id);
            const deliveries = this.store.rows('SELECT * FROM batch_deliveries WHERE batchId=?', batch.id);
            for (const delivery of deliveries) {
                // A request already attempted must never retry with a different body.
                // Keep its certainty flag and accept late receipts on this same row.
                if (delivery.status === 'sending' || delivery.status === 'pending' && (delivery.attempts || !retained.length)
                    || !retained.length && ['blocked','deferred','failed','expired'].includes(String(delivery.status))) {
                    this.update(delivery, { status: 'cancelled', error: null });
                }
            }
            if (!retained.length && !deliveries.length) {
                this.store.updateBatch(batch.id, { status: 'cancelled', error: null });
            }
        }
        this.store.db.prepare('DELETE FROM batch_traces WHERE traceId IN (SELECT value FROM json_each(?))').run(keys);
    }
    expire() {
        for (const delivery of this.store.rows("SELECT * FROM batch_deliveries WHERE status IN ('pending','sending','blocked','failed') AND enqueuedAt<=? ORDER BY enqueuedAt LIMIT 100", Date.now() - retentionMs))
            this.update(delivery, { status: 'expired', error: '上传任务已超过 7 天，已过期' });
    }
    nextRun(statuses: readonly string[] = ['pending']): number | undefined {
        const expiry = this.store.row("SELECT MIN(enqueuedAt) AS time FROM batch_deliveries WHERE status IN ('pending','sending','blocked','failed')")?.time;
        let next = expiry === null || expiry === undefined ? undefined : Number(expiry) + retentionMs;
        const config = this.store.config?.value;
        if (!statuses.length || config && (config.paused || connectionError(config))) return next;
        const due = this.store.row(`SELECT MIN(d.nextRunAt) AS time FROM batch_deliveries d JOIN batches b ON b.id=d.batchId
JOIN bindings binding ON binding.objectId=b.objectId AND binding.connectionId=d.connectionId AND binding.spaceId=d.spaceId
WHERE d.status IN (${statuses.map(() => '?').join(',')}) AND b.connectionId=d.connectionId AND (? IS NULL OR d.connectionId=?)
AND (d.status<>'accepted' OR NULLIF(TRIM(d.taskId),'') IS NOT NULL)
AND (d.status='accepted' OR d.enqueuedAt>?)`, ...statuses, config ? this.store.connectionId() : null, config ? this.store.connectionId() : null, Date.now() - retentionMs)?.time;
        if (due !== null && due !== undefined) next = Math.min(next ?? Infinity, Number(due));
        return next;
    }
    private due(status: 'pending' | 'accepted', limit = 20): Row[] {
        const config = this.store.config?.value;
        if (config && (config.paused || connectionError(config))) return [];
        return this.store.rows(`SELECT d.*,b.sessionId,b.objectId,b.messages FROM batch_deliveries d JOIN batches b ON b.id=d.batchId
JOIN bindings binding ON binding.objectId=b.objectId AND binding.connectionId=d.connectionId AND binding.spaceId=d.spaceId
WHERE d.status=? AND d.nextRunAt<=? AND b.connectionId=d.connectionId AND (? IS NULL OR d.connectionId=?)
AND (d.status<>'accepted' OR NULLIF(TRIM(d.taskId),'') IS NOT NULL)
AND (d.status='accepted' OR d.enqueuedAt>?) ORDER BY CASE WHEN d.status='pending' AND d.kind='live' THEN 0 ELSE 1 END,d.nextRunAt,d.enqueuedAt,b.rowid LIMIT ?`, status, Date.now(), config ? this.store.connectionId() : null, config ? this.store.connectionId() : null, Date.now() - retentionMs, limit) as Row[];
    }
    pending() { return this.due('pending'); }
    nextPending() { return this.due('pending', 1)[0]; }
    ready(delivery: Row): Row | undefined {
        const current = this.store.row(`SELECT d.*,b.sessionId,b.objectId,b.messages FROM batch_deliveries d JOIN batches b ON b.id=d.batchId
WHERE d.batchId=? AND d.connectionId=? AND d.spaceId=? AND d.status='pending'`, delivery.batchId, delivery.connectionId, delivery.spaceId) as Row | undefined;
        if (!current) return undefined;
        if (Number(current.attempts) > 0 && Number(current.acceptanceUnknown) > 0) {
            this.update(current, { status: 'blocked', error: '此前上传结果未确认，保留原快照；请核验回执后再显式补传' });
            return undefined;
        }
        if (Number(current.enqueuedAt) + retentionMs <= Date.now()) {
            this.update(current, { status: 'expired', error: '上传任务已超过 7 天，已过期' }); return undefined;
        }
        const config = this.store.config?.value;
        const scope = this.store.memory.get(String(current.objectId));
        if (scope && !this.store.memory.configured(scope.agentType)) {
            this.update(current, { status: 'cancelled', error: 'Agent 接入已断开' });
            return undefined;
        }
        if (Number(current.nextRunAt) > Date.now() || config && (config.paused || connectionError(config))
            || !this.store.matchesConnection(String(current.connectionId)) || !scope || scope.connectionId !== current.connectionId || !scope.spaceIds.includes(String(current.spaceId))) return undefined;
        const row = this.store.row('SELECT * FROM batches WHERE id=?', current.batchId)!;
        const batch = { ...row, messages: JSON.parse(String(row.messages)), uploaded: !!row.uploaded } as Batch;
        if (batch.connectionId !== current.connectionId) return undefined;
        const automatic = current.kind === 'history'
            && this.store.row("SELECT 1 FROM sqlite_master WHERE type='table' AND name='auto_history_jobs'")
            && this.store.row('SELECT cutoff FROM auto_history_jobs WHERE batchId=?',current.batchId);
        // Automatic snapshots index exactly the selected source traces when they are written.
        const rows = automatic ? this.store.rows(`SELECT DISTINCT t.sessionId,t.conversationId FROM batch_traces bt
            JOIN traces t ON t.id=bt.traceId WHERE bt.batchId=?`,batch.id) : this.rowsForBatch(batch);
        if (current.kind === 'live' && this.overlapsUploadPause(batch, rows)) {
            this.update(current, { status: 'cancelled' });
            return undefined;
        }
        if (!this.fits(String(current.sessionId), String(current.spaceId), batch.messages)) {
            if (Number(current.attempts) > 0) {
                this.update(current, {status:'blocked',error:'当前配置容量小于已尝试请求；保留原快照，请恢复容量后核对'});
                return undefined;
            }
            // The automatic job owns the ordered manifest and can regenerate this unsent
            // batch in source order, including recovered per-message times.
            if (automatic) {
                this.update(current, {status:'cancelled',error:null});
                return undefined;
            }
            this.store.db.exec('SAVEPOINT repack');
            try {
                this.update(current, {status:'cancelled',error:null});
                const lastRow = Number(this.store.row('SELECT MAX(rowid) AS id FROM batch_deliveries')?.id ?? 0);
                const projected = this.store.uploadTraces(batch.sessionId, rows.map((row): Row => ({ ...row,
                    message: JSON.parse(row.message), sourceId: row.canonicalSourceId ?? row.sourceId })));
                const frozen = batch.messages.map(message => {
                    const id = uploadFragment(message)?.source.id ?? message.id;
                    const owner = projected.find(row => row.message.id === id);
                    if (!owner) throw new Error('待拆批消息无法定位原始轨迹，完整快照已保留');
                    return { ...owner, message };
                });
                const parts = splitUploadRows(frozen, this.store.uploadMaxTokens);
                const bytes = parts.reduce((sum, part) => sum + Buffer.byteLength(JSON.stringify(part.map(row => row.message))), 0);
                if (!this.canQueue(parts.length, bytes)) {
                    this.store.db.exec('ROLLBACK TO repack; RELEASE repack');
                    this.update(current, {nextRunAt: Date.now() + 60000});
                    return undefined;
                }
                for (const part of parts) this.queue(String(current.objectId), batch.sessionId, String(current.baseUrl), String(current.spaceId), part, String(current.kind));
                this.store.db.prepare('UPDATE batch_deliveries SET enqueuedAt=? WHERE rowid>?').run(Number(current.enqueuedAt), lastRow);
                this.store.db.exec('RELEASE repack');
            } catch (error) { this.store.db.exec('ROLLBACK TO repack; RELEASE repack'); throw error; }
            const replacement = this.pending().find(row => row.objectId === current.objectId && row.spaceId === current.spaceId);
            return replacement ? this.ready(replacement) : undefined;
        }
        const excluded = automatic
            ? rows.some(row => !this.historicalTurnAllowed(String(row.sessionId),String(row.conversationId),String(automatic.cutoff)))
            : rows.some(row => row.conversationId && this.store.creation.turnExcluded(String(row.sessionId), String(row.conversationId)));
        if (excluded) {
            this.update(current, { status: 'cancelled' }); return undefined;
        }
        if (current.kind === 'live' && !this.store.creation.liveRowsAllowed(batch.sessionId, String(current.spaceId), String(current.baseUrl), rows)) {
            this.update(current, { status: 'cancelled' }); return undefined;
        }
        if (current.kind === 'live' && !batch.attempts && batch.conversationId) {
            // A different request may have appended content while an earlier upload awaited.
            // Claim the latest body only at the first attempt; retries keep that body frozen.
            const binding = this.store.row('SELECT COALESCE(captureStartsAt,boundAt) AS captureStart FROM bindings WHERE objectId=? AND spaceId=? AND baseUrl=?', current.objectId, current.spaceId, current.baseUrl);
            const projected = this.store.uploadTraces(batch.sessionId, rows.map((row): Row => ({ ...row, message: JSON.parse(row.message), sourceId: row.canonicalSourceId ?? row.sourceId })));
            const eligible = projected.filter(row => binding && this.store.memory.allows(String(current.objectId), this.time(row)) && this.time(row) >= String(binding.captureStart));
            if (eligible.length !== projected.length || !eligible.length) {
                // A split from a shared snapshot adds a physical body; the target count stays unchanged.
                const shared = this.store.row("SELECT 1 FROM batch_deliveries WHERE batchId=? AND spaceId<>? AND status IN ('pending','sending','accepted') LIMIT 1",batch.id,current.spaceId);
                if (eligible.length && shared && !this.canQueue(0,Buffer.byteLength(JSON.stringify(eligible.map(row => row.message))))) {
                    this.update(current, {nextRunAt: Date.now() + 60000});
                    return undefined;
                }
                this.update(current, { status: 'cancelled' });
                if (!eligible.length) return undefined;
                const batchId = this.queue(String(current.objectId), String(current.sessionId), String(current.baseUrl), String(current.spaceId), eligible, 'live');
                if (!batchId) return undefined;
                this.store.db.prepare('UPDATE batch_deliveries SET enqueuedAt=? WHERE batchId=?').run(Number(current.enqueuedAt), batchId);
                return this.ready({ ...current, batchId });
            }
            this.store.db.prepare('DELETE FROM batch_traces WHERE batchId=?').run(batch.id);
            this.indexBatch(batch, rows);
        }
        return current;
    }
    isPending(delivery: Row) {
        return !!this.store.row("SELECT 1 FROM batch_deliveries WHERE batchId=? AND connectionId=? AND spaceId=? AND status IN ('pending','sending')", delivery.batchId, delivery.connectionId, delivery.spaceId);
    }
    /** Only explicit token-limit rejections authorize replacing a tried request with smaller bodies. */
    splitRejected(delivery: Row, retryAfterMs = 0): boolean {
        const row = this.store.row('SELECT * FROM batches WHERE id=?', delivery.batchId);
        if (!row) return false;
        const batch = { ...row, messages: JSON.parse(String(row.messages)) } as Batch;
        const sources = this.rowsForBatch(batch);
        const projected = this.store.uploadTraces(batch.sessionId, sources.map((row): Row => ({ ...row,
            message: JSON.parse(row.message), sourceId: row.canonicalSourceId ?? row.sourceId })));
        let parts: Row[][];
        try {
            const frozen = batch.messages.map(message => {
                const id = uploadFragment(message)?.source.id ?? message.id;
                const owner = projected.find(row => row.message.id === id);
                if (!owner) throw new Error('待拆批消息无法定位原始轨迹，完整快照已保留');
                return { ...owner, message };
            });
            parts = splitRejectedUpload(frozen, this.store.uploadMaxTokens);
        } catch (error) {
            this.update(delivery, { status: 'blocked', error: error instanceof Error ? error.message : String(error) });
            this.recordLateRejection(delivery);
            return true;
        }
        this.store.db.exec('SAVEPOINT rejected_upload');
        try {
            this.update(delivery, { status: 'cancelled', error: '云端明确拒绝单批 token 超限，保留原快照并拆为较小批次' });
            this.recordLateRejection(delivery);
            const bytes = parts.reduce((sum, part) => sum + Buffer.byteLength(JSON.stringify(part.map(row => row.message))), 0);
            if (!this.canQueue(parts.length, bytes)) {
                this.store.db.exec('ROLLBACK TO rejected_upload; RELEASE rejected_upload');
                return false;
            }
            for (const part of parts) {
                const id = this.queue(batch.objectId, batch.sessionId, String(delivery.baseUrl), String(delivery.spaceId), part, String(delivery.kind));
                if (id) this.store.db.prepare('UPDATE batch_deliveries SET enqueuedAt=?,nextRunAt=? WHERE batchId=?')
                    .run(Number(delivery.enqueuedAt), Date.now() + retryAfterMs, id);
            }
            this.store.db.exec('RELEASE rejected_upload');
            return true;
        } catch (error) { this.store.db.exec('ROLLBACK TO rejected_upload; RELEASE rejected_upload'); throw error; }
    }
    recordLateRejection(delivery: Row) {
        this.store.db.prepare(`UPDATE batch_deliveries SET acceptanceUnknown=0
            WHERE batchId=? AND connectionId=? AND spaceId=? AND status IN ('cancelled','expired','blocked')`)
            .run(delivery.batchId,delivery.connectionId,delivery.spaceId);
    }
    accepted() { return this.due('accepted'); }
    /** A valid acceptance receipt completes our upload responsibility, regardless of later extraction. */
    settleAccepted() {
        const connection = this.store.config ? this.store.connectionId() : null;
        const rows = this.store.rows(`SELECT d.*,b.objectId FROM batch_deliveries d JOIN batches b ON b.id=d.batchId
            WHERE NULLIF(TRIM(d.taskId),'') IS NOT NULL AND d.acceptanceUnknown=0
            AND d.status IN ('accepted','processing-failed','pending','failed')
            AND (d.status<>'accepted' OR d.processingStatus IS NOT NULL OR d.error IS NOT NULL)
            AND (? IS NULL OR d.connectionId=?) ORDER BY d.enqueuedAt LIMIT 100`, connection, connection);
        const jobs = this.store.row("SELECT 1 FROM sqlite_master WHERE name='auto_history_jobs'");
        for (const delivery of rows) {
            this.update(delivery, {status:'accepted',processingStatus:null,error:null,nextRunAt:0});
            if (jobs) this.store.db.prepare(`UPDATE auto_history_jobs SET phase='upload',error=NULL
                WHERE phase='failed' AND batchId=? AND scopeId=? AND spaceId=?
                AND cutoff=(SELECT boundAt FROM bindings WHERE objectId=? AND spaceId=? AND connectionId=?)`)
                .run(String(delivery.batchId),String(delivery.objectId),String(delivery.spaceId),String(delivery.objectId),String(delivery.spaceId),String(delivery.connectionId));
        }
    }
    update(delivery: Row, values: Row) {
        const fields = Object.keys(values);
        if (!fields.every(field => ['status', 'attempts', 'taskId', 'processingStatus', 'error', 'userId', 'memoryIds', 'nextRunAt'].includes(field))) throw new Error('非法上传状态字段');
        // Keep certainty independent of scheduling state across cancellation, expiry, and rebinding.
        const certainty = values.status === 'sending' ? ',acceptanceUnknown=1'
            : ['pending','failed','accepted','completed','processing-failed'].includes(values.status) ? ',acceptanceUnknown=0' : '';
        this.store.db.prepare(`UPDATE batch_deliveries SET ${fields.map(field => field + '=?').join(',')}${certainty} WHERE batchId=? AND connectionId=? AND spaceId=?`)
            .run(...fields.map(field => field === 'memoryIds' && Array.isArray(values[field]) ? JSON.stringify(values[field]) : values[field]), delivery.batchId, delivery.connectionId, delivery.spaceId);
        const rows = this.store.rows('SELECT * FROM batch_deliveries WHERE batchId=?', delivery.batchId) as Row[];
        const received = rows.every(row => ['accepted', 'completed', 'processing-failed'].includes(row.status));
        const status = rows.every(row => row.status === 'skipped') ? 'skipped' : rows.every(row => row.status === 'cancelled') ? 'cancelled' : rows.every(row => ['completed','skipped'].includes(row.status)) ? 'completed' : received ? rows.some(row => row.status === 'processing-failed') ? 'processing-failed' : 'accepted'
            : rows.some(row => row.status === 'pending' || row.status === 'sending') ? 'pending' : rows.some(row => row.status === 'blocked') ? 'blocked' : rows.some(row => row.status === 'expired') ? 'expired' : 'failed';
        this.store.updateBatch(delivery.batchId, { status, uploaded: received, attempts: Math.max(...rows.map(row => Number(row.attempts))),
            spaceIds: rows.map(row => String(row.spaceId)), taskId: rows.length === 1 ? rows[0]!.taskId : null,
            processingStatus: rows.length === 1 ? rows[0]!.processingStatus : null, error: rows.find(row => row.error)?.error ?? null });
    }
}
