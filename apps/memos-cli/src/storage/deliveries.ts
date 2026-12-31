import { withoutHostContext } from '../adapters/codex-cli/content-normalizer.ts';
import { sidebarAgent } from '../adapters/_shared/sidebar-project.ts';
import { readTrace } from './trace-content.ts';
import { projectUploadCalls, sourceMessageId } from './upload-filter.ts';
import { internalId } from './internal-ids.ts';
import { connectionError, historyLimits, shiftCalendarMonths } from '../config/config.ts';
import { messageRequest, uploadBudget } from '../cloud/upload.ts';
import { matchingReceipt, receiptRange, independentCalls, type UploadBudget, splitUploadRows, pendingUploadRows, restoreUploadFragments, uploadFragment } from '../cloud/upload-capacity.ts';
import { uploadMessages } from '../adapters/_shared/message-content.ts';
import { randomUUID } from 'node:crypto';
import { chmodSync } from 'node:fs';
import { isDeepStrictEqual } from 'node:util';
import { object } from '../adapters/_shared/transcript.ts';
import type { Message, TraceInput } from '../adapters/types.ts';
import type { Store, Batch } from './store.ts';
import { isTraceControl } from '../adapters/_shared/bind-records.ts';
import { orderCaptured } from './turn-capture.ts';
import { orderTurnTraces } from './trace-order.ts';

type Row = Record<string, any>;
export type UploadTarget = { scopeId: string; spaceId: string };
const oversizedCall = 'OVERSIZED_CALL_SKIPPED';
const capacityError = '整轮轨迹超出保守上传容量；完整内容已保留';
export const retentionMs = 7 * 24 * 60 * 60 * 1000;
export function retryDelay(attempts: number, retryAfterMs = 0): number {
    return Math.max([5000, 15000, 30000, 60000, 300000, 900000][Math.min(Math.max(attempts - 1, 0), 5)]!, retryAfterMs);
}
export type HistoryRecord = { nativeSessionId: string; sourceId: string; replay?: TraceInput & {conversationId:string} };

// A replay may recover the host time or transport ID after a receipt was
// written. Recreate only exact missing-field variants; never match by ID alone.
function* toolLayouts(message: Message) {
    yield message;
    if (message.role !== 'tool' || uploadFragment(message)) return;
    const { chat_time, ...untimed } = message;
    if (chat_time !== undefined) yield untimed;
    if (message.id !== undefined) {
        const { id: _id, ...anonymous } = message;
        yield anonymous;
        if (chat_time !== undefined) {
            const { id: _oldId, ...old } = untimed;
            yield old;
        }
    }
}

// Match a destination's existing receipts in their original layout, including
// partial uploads. Never reintroduce content removed by the current upload filter.
function receiptLayout(row: Row, receipts: Message[]): Row[] {
    const message = row.message as Message;
    if (!receipts.length) return [row];
    // A previously sent tool result owns its original offsets at this destination.
    // Buffered continuations are checked again and must never expand to the full body.
    const previousTool = row.previousToolMessage as Message | undefined;
    if (message.role === 'tool' && !uploadFragment(message)) {
        const keys = new Set(receipts.flatMap(receipt => {
            const fragment = uploadFragment(receipt);
            return fragment ? [fragment.key] : [];
        }));
        if (keys.size) {
            for (const body of previousTool ? [message, previousTool] : [message]) {
                for (const layout of toolLayouts(body)) {
                    if (keys.has(receiptRange(layout).key)) return [{ ...row, message: layout }];
                }
            }
        }
        // matchMessages verifies the complete body and legacy metadata.
        if (previousTool && receipts.some(receipt => !uploadFragment(receipt) && receipt.role === 'tool' &&
            receipt.tool_call_id === previousTool.tool_call_id && receipt.content === previousTool.content))
            return [{ ...row, message: previousTool }];
    }
    const parts = independentCalls(message);
    if (parts.length > 1 && parts.some(part => receipts.some(receipt => {
        const fragment = uploadFragment(receipt);
        if (!fragment) return isDeepStrictEqual(part,receipt);
        const {content,...metadata} = part;
        return typeof content === 'string' && fragment.total === content.length && isDeepStrictEqual(metadata,fragment.source)
            && content.slice(fragment.start,fragment.end) === receipt.content;
    }))) return parts.map(message => ({...row,message}));
    const source = readTrace(row).raw.message as Message | undefined;
    if (!source || !message.id || (!Array.isArray(source.content) && source.role !== 'tool')) return [row];
    if (!message.tool_calls?.length && message.role !== 'tool') return [row];
    const original = { ...source, id: source.id ?? message.id };
    if (!isDeepStrictEqual(uploadMessages(original), [message])) return [row];
    const previous = uploadMessages(original, true);
    if (isDeepStrictEqual(previous, [message])) return [row];
    const legacy = previous.some(part => receipts.some(receipt => {
        const fragment = uploadFragment(receipt);
        if (fragment) return fragment.source.id === part.id && typeof part.content === 'string'
            && fragment.total === part.content.length && part.content.slice(fragment.start,fragment.end) === receipt.content;
        return receipt.id === part.id && receipt.content === part.content;
    }));
    return legacy ? previous.map(message => ({...row,message})) : [row];
}

/** One immutable batch body, with independent receipts for each destination. */
export class Deliveries {
    private store: Store;
    private budget(sessionId: string, spaceId: string, userId = this.store.config?.value.uploadUserId ?? '') {
        return uploadBudget(this.store.uploadMaxTokens, userId, this.store.session(sessionId)!, spaceId);
    }
    private projectCalls<T extends Row>(rows: T[], budget: UploadBudget) {
        return projectUploadCalls(rows, budget, row => {
            const message = oversizedCall + ' session=' + row.sessionId + ' trace=' + row.id;
            if (!this.store.row('SELECT 1 FROM diagnostics WHERE message=? LIMIT 1', message)) this.store.diagnostic(message);
        });
    }
    constructor(store: Store) {
        this.store = store;
        store.db.exec(`CREATE TABLE IF NOT EXISTS batch_traces(batchId TEXT NOT NULL REFERENCES batches(id),traceId INTEGER NOT NULL REFERENCES traces(id),PRIMARY KEY(batchId,traceId));
CREATE TABLE IF NOT EXISTS batch_deliveries(batchId TEXT NOT NULL REFERENCES batches(id),baseUrl TEXT NOT NULL,spaceId TEXT NOT NULL,kind TEXT NOT NULL,status TEXT NOT NULL,attempts INTEGER NOT NULL DEFAULT 0,taskId TEXT,processingStatus TEXT,error TEXT,PRIMARY KEY(batchId,baseUrl,spaceId));
CREATE INDEX IF NOT EXISTS late_live_traces ON traces(conversationId,sessionId) WHERE isLive=1 AND batchId IS NULL;
CREATE INDEX IF NOT EXISTS delivery_trace ON batch_traces(traceId,batchId);
-- A late result can remove an earlier call from an already indexed, unsent turn.
CREATE TRIGGER IF NOT EXISTS refresh_snapshot_links AFTER UPDATE OF messageTraceIds ON batches
WHEN NEW.messageTraceIds IS NOT NULL AND NEW.messageTraceIds IS NOT OLD.messageTraceIds
    AND EXISTS(SELECT 1 FROM batch_traces WHERE batchId=NEW.id)
BEGIN
    DELETE FROM batch_traces WHERE batchId=NEW.id;
    INSERT INTO batch_traces(batchId,traceId) SELECT DISTINCT NEW.id,value FROM json_each(NEW.messageTraceIds);
END`);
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
        // Keep the original per-Space status authoritative, even for late acknowledgements.
        store.db.exec(`CREATE TABLE IF NOT EXISTS history_receipts(
            batchId TEXT NOT NULL REFERENCES batches(id) ON DELETE CASCADE, turnId TEXT NOT NULL,
            sourceKey TEXT NOT NULL, digest TEXT NOT NULL, start INTEGER NOT NULL, end INTEGER NOT NULL, temporary INTEGER NOT NULL);
            CREATE INDEX IF NOT EXISTS receipt_turn ON history_receipts(turnId);
            CREATE INDEX IF NOT EXISTS receipt_source ON history_receipts(sourceKey,batchId);
            CREATE INDEX IF NOT EXISTS receipt_batch ON history_receipts(batchId);
            CREATE TRIGGER IF NOT EXISTS release_history_body AFTER UPDATE OF status ON batch_deliveries
            WHEN NEW.kind='history' AND NEW.status IN ('accepted','completed','processing-failed','cancelled','failed','skipped','expired')
                AND EXISTS(SELECT 1 FROM history_receipts WHERE batchId=NEW.batchId AND temporary=1)
            BEGIN UPDATE batches SET messages='[]' WHERE id=NEW.batchId; END`);
        if (!store.rows('PRAGMA table_info(history_receipts)').some(column=>column.name==='targets'))
            store.db.exec('ALTER TABLE history_receipts ADD COLUMN targets TEXT');
        store.admitsSnapshot = (targets, bytes, replacing) => this.canQueue(targets, bytes, replacing);

        // A process may have exited after cloud acceptance but before saving its receipt.
        for (const delivery of this.store.rows("SELECT * FROM batch_deliveries WHERE status='sending'"))
            this.update(delivery, { status: 'blocked', error: '上传期间服务退出，上传结果待核对；已停止自动重试并保留原快照' });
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
        if (!columns.some(column => column.name === 'acceptedAt')) {
            // Older databases have no acceptance clock. Give existing task owners one full query window.
            this.store.db.exec('BEGIN IMMEDIATE');
            try {
                this.store.db.exec('ALTER TABLE batch_deliveries ADD COLUMN acceptedAt INTEGER');
                this.store.db.prepare("UPDATE batch_deliveries SET acceptedAt=? WHERE nullif(trim(taskId),'') IS NOT NULL").run(Date.now());
                this.store.db.exec('COMMIT');
            } catch (error) { this.store.db.exec('ROLLBACK'); throw error; }
        }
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
        this.store.db.exec('CREATE INDEX IF NOT EXISTS delivery_task ON batch_deliveries(taskId) WHERE taskId IS NOT NULL');
        this.store.db.exec('CREATE INDEX IF NOT EXISTS delivery_due ON batch_deliveries(status,nextRunAt,enqueuedAt); CREATE INDEX IF NOT EXISTS delivery_expiry ON batch_deliveries(status,enqueuedAt)');
    }
    private rememberReceipt(batchId: string, row: Row, message: Message, targets: string | null = null) {
        const {key,start,end} = receiptRange(message);
        this.store.db.prepare('INSERT INTO history_receipts(batchId,turnId,sourceKey,digest,start,end,temporary,targets) VALUES(?,?,?,?,?,?,?,?)')
            .run(batchId,row.conversationId,row.replayKey ?? sourceMessageId(row),key,start,end,row.replayKey ? 1 : 0,targets);
    }
    expireHistoryBodies(cutoff: number) {
        // Also scrub blocked/uncertain snapshots without releasing the reservation.
        this.store.db.prepare(`UPDATE batches SET messages='[]' WHERE messages<>'[]' AND id IN (
            SELECT d.batchId FROM batch_deliveries d WHERE d.status='blocked' AND d.enqueuedAt<=?
            AND EXISTS(SELECT 1 FROM history_receipts r WHERE r.batchId=d.batchId AND r.temporary=1))`).run(cutoff);
    }
    /** One trace may own several messages. Preserve snapshot order, including repeated IDs. */
    private snapshotRows(batch: Batch) {
        if (!batch.messageTraceIds) return;
        const rows = this.store.rows(`SELECT t.id,t.sessionId,t.conversationId,t.batchId,t.receivedAt,m.originSessionId,m.nativeTurnId
            FROM json_each(?) j JOIN traces t ON t.id=j.value AND t.sessionId=?
            LEFT JOIN codex_event_meta m ON m.traceId=t.id ORDER BY j.key`, batch.messageTraceIds, batch.sessionId);
        if (rows.length !== batch.messages.length) return;
        return rows.map((row, index): Row & {message: Message} => ({ ...row, message: batch.messages[index]! }));
    }
    private sourceRows(batch: Batch): Row[] {
        const rows = this.store.rows(`SELECT t.*,s.nativeSessionId,m.sourceId AS canonicalSourceId,m.originSessionId,m.nativeTurnId,m.sourceOrdinal FROM traces t JOIN sessions s ON s.id=t.sessionId
LEFT JOIN codex_event_meta m ON m.traceId=t.id WHERE t.sessionId=? AND (t.batchId=? OR t.conversationId=? OR EXISTS(SELECT 1 FROM batch_traces bt WHERE bt.batchId=? AND bt.traceId=t.id)
OR t.conversationId IN (SELECT related.conversationId FROM traces related WHERE related.batchId=? OR EXISTS(SELECT 1 FROM batch_traces bt WHERE bt.batchId=? AND bt.traceId=related.id)))
ORDER BY COALESCE(CASE WHEN m.traceId IS NOT NULL THEN json_extract(t.message,'$.chat_time') END,t.createdAt),m.sourceOrdinal,t.id`, batch.sessionId, batch.id, batch.conversationId, batch.id, batch.id, batch.id) as Row[];
        if (!batch.conversationId || !rows.some(row => row.canonicalSourceId)) return rows;
        // Legacy batches lack a message-to-trace map. Reuse the original round's causal order.
        const selected = new Map(rows.map(row => [row.id, row]));
        return this.store.codex.orderedRoundRecords(batch.conversationId).flatMap(row => selected.get(row.id) ?? []);
    }
    private projectSources(batch: Batch, rows: Row[]) {
        const sources = rows.map((row): Row & {message: Message} => ({ ...row, message: JSON.parse(row.message), sourceId: row.canonicalSourceId ?? row.sourceId }));
        return this.store.uploadTraces(batch.sessionId, batch.conversationId ? orderTurnTraces(sources) : sources);
    }
    /** Resolve old wire layouts only on a receipt miss, once per batch across all Spaces. */
    private receiptSource(batch: Batch) {
        let sources: Map<number, Row> | undefined;
        return (row: Row) => {
            sources ??= new Map(this.projectSources(batch, orderCaptured(this.sourceRows(batch))).map(source => [source.id, source]));
            return { ...sources.get(row.id), ...row };
        };
    }
    private replayRows(batch: Batch): Row[] {
        return this.store.rows(`SELECT turnId AS conversationId,sourceKey AS replayKey,? AS sessionId
            FROM history_receipts WHERE batchId=? AND temporary=1 ORDER BY rowid`,batch.sessionId,batch.id);
    }
    private rowsForBatch(batch: Batch): Row[] {
        const rows = this.sourceRows(batch).filter(row => !isTraceControl({ sourceId: String(row.sourceId), raw: JSON.parse(String(row.raw)), message: JSON.parse(String(row.message)) }));
        const filtered = this.store.uploadTraces(batch.sessionId, rows.map((row): Row => ({ ...row, message: JSON.parse(row.message), sourceId: row.canonicalSourceId ?? row.sourceId })), 'receipt');
        const layout = filtered.flatMap(row => receiptLayout(row,batch.messages));
        const used = this.matchMessages(layout, batch.messages, true);
        const linked = new Set(this.store.rows('SELECT traceId FROM batch_traces WHERE batchId=?', batch.id).map(row => Number(row.traceId)));
        const indices = new Map<number, number[]>();
        layout.forEach((row, index) => { const id = Number(row.id); indices.set(id, [...indices.get(id) ?? [], index]); });
        // Index partial projections too; coverage combines receipts across batches.
        // Proven duplicate wrappers remain indexed without entering the body.
        return orderCaptured(rows.filter(row => linked.has(Number(row.id)) || !indices.has(Number(row.id)) || indices.get(Number(row.id))!.some(index => used.has(index))));
    }
    /** Resolve a frozen body against the original source before applying today's capacity. */
    private frozenRows(batch: Batch, rows: Row[]): (Row & {message: Message})[] {
        if (rows[0]?.replayKey) {
            if (rows.length !== batch.messages.length) throw new Error('批次原始轨迹缺失或已排除');
            return batch.messages.map((message,index) => ({...rows[index],message}));
        }
        const sources = this.store.uploadTraces(batch.sessionId, rows.map((row): Row => ({
            ...row, message: JSON.parse(row.message), sourceId: row.canonicalSourceId ?? row.sourceId,
        })), 'receipt').flatMap(row => receiptLayout(row,batch.messages));
        return batch.messages.map(message => {
            const id = uploadFragment(message)?.source.id ?? message.id;
            const owner = sources.find(row => row.message.id === id)
                ?? sources.find(row => independentCalls(row.message).some(part => part.id === id))
                // A filtered legacy prompt still owns its frozen fragments.
                ?? (message.role === 'user' && id && this.store.session(batch.sessionId)?.agentType === 'codex-cli'
                    && rows.find(row => JSON.parse(row.message).id === id));
            if (!owner) throw new Error('待拆批消息无法定位原始轨迹，完整快照已保留');
            return { ...owner, message };
        });
    }
    private uploadableSelection(batch: Batch, frozen: (Row & {message: Message})[]) {
        const projected = this.projectSources(batch, orderCaptured(this.sourceRows(batch)));
        // A trace may produce multiple messages, and different traces may share a host message ID.
        const sources = new Map<string, Row>();
        for (const row of projected.flatMap(row => receiptLayout(row, batch.messages))) {
            for (const part of [row.message, ...independentCalls(row.message)])
                sources.set(JSON.stringify([row.id, part.id]), row);
        }
        return frozen.flatMap(row => {
            const id = uploadFragment(row.message)?.source.id ?? row.message.id;
            const source = sources.get(JSON.stringify([row.id, id]));
            return source ? [{ ...source, ...row }] : [];
        });
    }
    // A legacy fragment has no trustworthy text boundary of its own. Reuse the
    // original trace and select the same range of its cleaned projection.
    private codexSelection(batch: Batch, frozen: (Row & {message: Message})[]) {
        return frozen.flatMap(row => {
            const message = row.message;
            if (message.role !== 'user' || typeof message.content !== 'string') return [row];
            const range = uploadFragment(message);
            if (row.replayKey) {
                // Temporary history has already lost its source trace. New ranges
                // carry the decision made before splitting in queueHistoryPart.
                if (range) return range.codexInputChecked ? [row] : [];
                const content = withoutHostContext(message.content);
                return content ? [{...row, message:{...message, content}}] : [];
            }
            if (!range && withoutHostContext(message.content) === message.content) return [row];
            const trace = this.store.row(`SELECT json_extract(raw,'$.codexInputChecked') AS checked,
                CASE WHEN json_extract(raw,'$.codexInputChecked') IS NOT 1 THEN message END AS message
                FROM traces WHERE sessionId=? AND id=?`, batch.sessionId, row.id);
            if (trace?.checked) return [row];
            if (!trace) return [];
            const [source] = uploadMessages(JSON.parse(String(trace.message)));
            if (typeof source?.content !== 'string') return [];
            const content = withoutHostContext(source.content);
            if (!content) return [];
            if (content === source.content) return [row];
            const clean = range ? matchingReceipt({ ...range.source, role:'user', content }, range.start, range.end)
                : { ...message, content };
            return clean ? [{ ...row, message:clean }] : [];
        });
    }
    private rejectedResults(batch: Batch, current: Row) {
        if (!batch.messages.some(message => message.tool_call_id)) return;
        const skipped = this.store.rows(`SELECT DISTINCT t.conversationId, b.messages FROM batch_deliveries d
            JOIN batches b ON b.id=d.batchId JOIN batch_traces bt ON bt.batchId=b.id JOIN traces t ON t.id=bt.traceId
            WHERE b.sessionId=? AND d.connectionId=? AND d.spaceId=? AND d.status='skipped' AND d.error=?`,
            batch.sessionId, current.connectionId, current.spaceId, oversizedCall);
        if (!skipped.length) return;
        const ids = new Set(skipped.map(row => JSON.stringify([row.conversationId, JSON.parse(String(row.messages))[0]?.tool_calls?.[0]?.id])));
        return (row: Row) => !row.message.tool_call_id || !ids.has(JSON.stringify([row.conversationId, row.message.tool_call_id]));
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
    /** Preserve the host layout until there is evidence of a previous split at this destination. */
    private uncovered(row: Row, receipts: Message[]) {
        const original = { ...row, message: row.message as Message };
        if (!receipts.length) return [original];
        if (this.matchMessages([row],receipts).size) return [];
        if (row.previousCodexMessage && this.matchMessages([{ ...row, message: row.previousCodexMessage }],receipts).size) return [];
        const candidates = receipts.flatMap(message => independentCalls(message));
        const layout = receiptLayout(row,candidates);
        const covered = this.matchMessages(layout,candidates);
        return pendingUploadRows(layout.flatMap((part,index) => covered.has(index) ? [] : [{...part,message:part.message as Message}]),receipts);
    }
    private indexBatch(batch: Batch, rows?: Row[]) {
        if (this.store.row('SELECT 1 FROM batch_traces WHERE batchId=? LIMIT 1', batch.id)) return;
        for (const row of rows ?? this.rowsForBatch(batch)) this.store.db.prepare('INSERT OR IGNORE INTO batch_traces VALUES(?,?)').run(batch.id, Number(row.id));
    }
    /** A trace and its destination identify the reservation, independent of batch layout. */
    private pendingRow(row: Row, connectionId: string, spaceId: string, mode: 'live' | 'history', source?: (row: Row) => Row) {
        const rows = row.replayKey ? this.store.rows(`SELECT t.digest,t.start,t.end,d.acceptanceUnknown,d.status
            FROM history_receipts t JOIN batch_deliveries d ON d.batchId=t.batchId JOIN batches b ON b.id=t.batchId
            WHERE t.sourceKey=? AND b.sessionId=? AND d.connectionId=? AND d.spaceId=?
            AND (t.targets IS NULL OR EXISTS(SELECT 1 FROM json_each(t.targets) WHERE value=json_array(d.connectionId,d.spaceId)))
            AND (d.status IN ('accepted','completed','processing-failed','pending','sending') OR d.acceptanceUnknown=1)`,
            row.replayKey,row.sessionId,connectionId,spaceId) : this.store.rows(`SELECT b.messages,b.messageTraceIds IS NULL AS legacy,d.acceptanceUnknown,d.status FROM batch_traces t
            JOIN batch_deliveries d ON d.batchId=t.batchId JOIN batches b ON b.id=t.batchId
            WHERE t.traceId=? AND b.sessionId=? AND d.connectionId=? AND d.spaceId=?
              AND (d.status IN ('accepted','completed','processing-failed','pending','sending')
                OR d.acceptanceUnknown=1 OR (d.status='expired' AND ?='live'))`,Number(row.id),row.sessionId,connectionId,spaceId,mode);
        if (mode === 'history' && rows.some(item => item.acceptanceUnknown && item.status !== 'sending'))
            this.store.uploads.report('acceptance_unknown',{sessionId:String(row.sessionId),turnId:String(row.conversationId),spaceIds:[spaceId],connectionId});
        const projections = new Map<string,Message>();
        if (row.replayKey && rows.length) {
            const original = readTrace(row).raw.message as Message | undefined;
            const legacy = original && (Array.isArray(original.content) || original.role === 'tool')
                ? uploadMessages({...original,id:original.id ?? row.message.id},true) : [];
            if (row.previousToolMessage) legacy.push(row.previousToolMessage);
            if (row.previousCodexMessage) legacy.push(row.previousCodexMessage);
            for (const part of new Set<Message>([row.message,...independentCalls(row.message),...legacy]))
                for (const layout of toolLayouts(part)) projections.set(receiptRange(layout).key, layout);
        }
        const receipts = rows.flatMap(item => {
            if (!row.replayKey) return JSON.parse(String(item.messages)) as Message[];
            const part = projections.get(String(item.digest));
            const matched = part && matchingReceipt(part,Number(item.start),Number(item.end));
            return matched ? [matched] : [];
        });
        const pending = this.uncovered(row,receipts);
        return pending.length && source && rows.some(item => item.legacy) ? this.uncovered(source(row),receipts) : pending;
    }
    request(sessionId: string, spaceId: string, messages: Message[], userId = this.store.config?.value.uploadUserId ?? '') {
        return messageRequest(userId, this.store.session(sessionId)!, spaceId, messages);
    }
    private time(row: Row): string {
        const message = typeof row.message === 'string' ? JSON.parse(row.message) : row.message;
        return message?.chat_time ?? row.receivedAt ?? '';
    }
    private admitted(row: Row, scope: string, since: string, granted: boolean) {
        const time = this.time(row);
        return !!time && (granted || time >= since && this.store.memory.allows(scope,time));
    }
    /** Check the whole source turn even when this destination received only a subset of its traces. */
    private uploadPause(batch: Batch, rows: Row[]): 'overlap' | 'unknown' | false {
        const pauses = this.store.config?.value.uploadPauses;
        if (!pauses?.length) return false;
        const overlaps = (first: number, last: number) =>
            pauses.some(({ start, end }) => last >= start && (end === undefined || first < end));
        const turns = new Set(rows.map(row => row.conversationId).filter(Boolean));
        if (batch.conversationId) turns.add(batch.conversationId);
        for (const id of turns) {
            const turn = this.store.row('SELECT completedAt FROM turns WHERE id=?', id);
            if (!turn) return 'unknown';
            let first = Infinity;
            let last = turn.completedAt ? Date.parse(String(turn.completedAt)) : -Infinity;
            const sources = this.store.rows(`SELECT coalesce(json_extract(message,'$.chat_time'),receivedAt) AS time
                FROM traces WHERE sessionId=? AND conversationId=?`, batch.sessionId, id);
            for (const source of sources) {
                const time = Date.parse(String(source.time));
                first = Math.min(first, time);
                last = Math.max(last, time);
            }
            if (!Number.isFinite(first) || !Number.isFinite(last)) return 'unknown';
            if (overlaps(first, last)) return 'overlap';
        }
        for (const row of rows) {
            if (row.conversationId) continue;
            const time = Date.parse(this.time(row));
            if (!Number.isFinite(time)) return 'unknown';
            if (overlaps(time, time)) return 'overlap';
        }
        return false;
    }
    private releaseLocalSnapshot(batchId: string) {
        this.store.db.prepare("UPDATE batches SET status='local_only',messages='[]',messageTraceIds=NULL WHERE id=?").run(batchId);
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
        this.store.preparePendingUploads();
        // Recovery needs only metadata. The pending pass below loads eligible snapshots in order.
        const blocked = this.store.rows(`SELECT id,connectionId FROM batches
            WHERE status='blocked' AND uploaded=0 AND attempts=0 AND (error=? OR instr(error,?)=1)
            AND NOT EXISTS(SELECT 1 FROM batch_deliveries d WHERE d.batchId=batches.id AND d.kind='history')`,
            capacityError, 'A tool call exceeds the token limit');
        for (const batch of blocked) {
            if (!this.store.matchesConnection(String(batch.connectionId))) continue;
            const id = String(batch.id);
            this.store.updateBatch(id, { status: 'pending', error: null });
            this.store.db.prepare("UPDATE batch_deliveries SET status='pending',error=NULL WHERE batchId=? AND kind='live' AND status='blocked' AND attempts=0 AND acceptanceUnknown=0")
                .run(id);
        }
        if (this.canQueue()) {
            for (const batch of this.store.liveCandidates('deferred')) {
                if (!this.store.matchesConnection(batch.connectionId)) continue;
                if (!batch.spaceIds?.length) { this.store.updateBatch(batch.id, { status: 'cancelled' }); continue; }
                if (!this.canQueue(batch.spaceIds.length) || this.store.restoreDeferred(batch) === false) break;
                if (!this.canQueue()) break;
            }
        }
        this.queueCandidates(this.store.liveCandidates('pending'),false);
        this.queueCandidates(this.store.lateCandidates(),true);
    }
    private queueCandidates(batches: Iterable<Batch>, late: boolean) {
        for (const batch of batches) {
            if (!this.store.matchesConnection(batch.connectionId)) continue;
            const session = this.store.session(batch.sessionId);
            if (session?.agentType==='workbuddy' && batch.conversationId && this.store.row(
                "SELECT 1 FROM local_turn_state WHERE conversationId=? AND (captureStatus='incomplete' OR outcome IS NOT NULL)",batch.conversationId)) continue;
            const scope = session && this.store.uploads.authorized(session,batch.objectId,batch.id);
            if (this.store.row("SELECT 1 FROM batch_deliveries WHERE batchId=? AND kind='history'", batch.id)) continue;
            if (!scope || batch.connectionId !== scope.connectionId) {
                this.store.uploads.report(!session ? 'session_missing' : session.objectId !== batch.objectId ? 'session_project_mismatch'
                    : this.store.revokedSession(session.agentType,session.nativeSessionId) ? 'session_revoked' : 'binding_inactive',
                    {sessionId:batch.sessionId,batchId:batch.id,scopeId:batch.objectId,spaceIds:batch.spaceIds ?? [],connectionId:batch.connectionId});
                if (!this.store.row('SELECT 1 FROM batch_deliveries WHERE batchId=?', batch.id))
                    this.store.updateBatch(batch.id, { status: 'local_only' });
                continue;
            }
            const reservedTargets = late && batch.conversationId && this.store.row(
                'SELECT 1 FROM local_turn_state WHERE conversationId=? AND uploadTargets IS NOT NULL',batch.conversationId)
                ? this.store.uploads.reserved(scope.id,batch.conversationId) : batch.spaceIds;
            const targets = (reservedTargets ?? []).filter(id => scope.spaceIds.includes(id));
            const seen = new Set((late ? this.store.rows(`SELECT DISTINCT d.spaceId FROM traces t
                JOIN batch_traces bt ON bt.traceId=t.id JOIN batch_deliveries d ON d.batchId=bt.batchId
                WHERE t.conversationId=? AND d.connectionId=? AND d.kind='live' AND d.status<>'cancelled'`,
                batch.conversationId,scope.connectionId) : this.store.rows(
                'SELECT spaceId FROM batch_deliveries WHERE batchId=? AND connectionId=?',batch.id,scope.connectionId))
                .map(row => String(row.spaceId)));
            if (!late && seen.size && targets.every(id => seen.has(id))) continue;
            const snapshot = late ? undefined : this.snapshotRows(batch);
            const source = snapshot && this.receiptSource(batch);
            const rows = snapshot ?? (late || batch.conversationId ? orderCaptured(this.sourceRows(batch)) : this.rowsForBatch(batch));
            const pause = this.uploadPause(batch, rows);
            if (pause) {
                if (!this.store.row('SELECT 1 FROM batch_deliveries WHERE batchId=?', batch.id)) {
                    if (!late && pause === 'overlap') this.releaseLocalSnapshot(batch.id);
                    else this.store.updateBatch(batch.id, { status: 'local_only' });
                }
                continue;
            }
            const projected = snapshot ?? this.projectSources(batch, rows);
            if (!late) this.indexBatch(batch, projected);
            const claims: { spaceId: string; rows: Row[]; whole: boolean; budget: UploadBudget }[] = [];
            for (const spaceId of targets) {
                if (late ? !seen.has(spaceId) : seen.has(spaceId)) continue;
                if (!this.store.creation.liveRowsAllowed(batch.sessionId, spaceId, scope.baseUrl, rows)) continue;
                // Older content for a newly attached Space is owned by its automatic history manifest.
                const binding = this.store.row('SELECT COALESCE(captureStartsAt,boundAt) AS captureStart FROM bindings WHERE objectId=? AND spaceId=?', scope.id, spaceId);
                const budget = this.budget(batch.sessionId, spaceId);
                const trigger = batch.conversationId && this.store.creation.granted(batch.sessionId,batch.conversationId,spaceId);
                if (!binding || !projected.every(row=>this.admitted(row,scope.id,String(binding.captureStart),!!trigger))) continue;
                const eligible = this.projectCalls(projected,budget);
                const missing = eligible.flatMap(row => {
                    if (late && (row.batchId || !row.isLive)) return [];
                    return this.pendingRow(row,scope.connectionId,spaceId,'live',source);
                });
                if (!missing.length) continue;
                claims.push({ spaceId, budget, rows: missing, whole: !late && isDeepStrictEqual(missing.map(row => row.message), batch.messages) });
            }
            if (!claims.length) {
                if (!seen.size) this.store.uploads.report(!targets.length ? 'binding_inactive'
                    : !projected.length ? 'no_uploadable_messages' : projected.some(row=>!this.time(row)) ? 'message_time_missing' : 'outside_capture_window',
                    {sessionId:batch.sessionId,batchId:batch.id,spaceIds:batch.spaceIds ?? []});
                if (!this.store.row('SELECT 1 FROM batch_deliveries WHERE batchId=?', batch.id)) this.store.updateBatch(batch.id, {status:'local_only'});
                continue;
            }
            let plans: { spaceId: string; rows: Row[]; original: Batch | undefined }[];
            try {
                plans = claims.flatMap(claim => {
                    const parts = splitUploadRows(claim.rows as (Row & {message:Message})[], claim.budget);
                    return parts.map(rows => ({ spaceId: claim.spaceId, rows,
                        original: claim.whole && parts.length === 1 && isDeepStrictEqual(rows.map(row => row.message), batch.messages) ? batch : undefined }));
                });
            } catch (error) {
                this.store.uploads.report('split_failed',{sessionId:batch.sessionId,batchId:batch.id,spaceIds:targets});
                if (!late) this.store.updateBatch(batch.id, { status: 'blocked', error: error instanceof Error ? error.message : String(error) });
                continue;
            }
            const whole = plans.some(plan => plan.original);
            const existing = this.store.row(`SELECT COUNT(*) total, COUNT(*) FILTER (WHERE status IN ('pending','sending')) n
                FROM batch_deliveries WHERE batchId=?`, batch.id)!;
            let originalBytes = 0;
            const bytes = plans.reduce((sum, plan) => {
                const size = Buffer.byteLength(JSON.stringify(plan.rows.map(row => row.message)));
                if (plan.original) { if (originalBytes) return sum; originalBytes = size; }
                return sum + size;
            }, 0);
            // All-whole claims already fit the reservation made by liveSnapshot.
            const reserved = !Number(existing.n) && batch.spaceIds && plans.length === claims.length && plans.every(plan => plan.original) && plans.length <= batch.spaceIds.length;
            if (late ? !this.canQueue(plans.length,bytes) : !reserved && !this.canQueue(Number(existing.n) + plans.length, bytes, batch.id)) continue;
            this.store.db.exec('SAVEPOINT live_parts');
            try {
                for (const plan of plans)
                    this.queue(scope.id, batch.sessionId, scope.baseUrl, plan.spaceId, plan.rows, 'live', plan.original);
                if (late || snapshot?.some(row => row.batchId === null)) {
                    // A late trace is covered only after the split destinations are queued too.
                    this.store.db.prepare('UPDATE traces SET batchId=? WHERE sessionId=? AND conversationId=? AND isLive=1 AND batchId IS NULL')
                        .run(batch.id,batch.sessionId,batch.conversationId);
                }
                if (!late && !whole && !Number(existing.n)) {
                    // Keep the parent when any destination or part of the original snapshot was omitted.
                    if (!existing.total && claims.length === batch.spaceIds?.length && claims.every(claim => claim.whole))
                        this.releaseLocalSnapshot(batch.id);
                    else this.store.updateBatch(batch.id, { status: 'local_only' });
                }
                this.store.db.exec('RELEASE live_parts');
            } catch (error) { this.store.db.exec('ROLLBACK TO live_parts; RELEASE live_parts'); throw error; }
        }
    }
    private queue(scopeId: string, sessionId: string, baseUrl: string, spaceId: string, rows: Row[], kind: string, original?: Batch) {
        if (!rows.length) return undefined;
        const messages = original?.messages ?? rows.map(row => row.message);
        const budget = this.budget(sessionId, spaceId);
        const oversized = budget.tokens(messages) > budget.limit;
        const error = oversized ? capacityError : null;
        const batchId = original?.id ?? randomUUID();
        // A whole turn is already stored and indexed. Each Space only needs a delivery.
        if (!original) {
            const traceIds = rows.some(row => row.replayKey) ? null : JSON.stringify(rows.map(row => row.id));
            this.store.db.prepare('INSERT INTO batches(id,sessionId,objectId,messages,messageTraceIds,status,error,createdAt) VALUES(?,?,?,?,?,?,?,?)')
                .run(batchId, sessionId, scopeId, JSON.stringify(messages), traceIds, error ? 'blocked' : 'pending', error, new Date().toISOString());
            for (const row of rows) {
                if (row.replayKey) this.rememberReceipt(batchId,row,row.message);
                else this.store.db.prepare('INSERT OR IGNORE INTO batch_traces VALUES(?,?)').run(batchId, Number(row.id));
            }
        }
        this.store.db.prepare('INSERT OR IGNORE INTO batch_deliveries(batchId,baseUrl,spaceId,kind,status,error,connectionId,enqueuedAt,nextRunAt) VALUES(?,?,?,?,?,?,?,?,?)')
            .run(batchId, baseUrl, spaceId, kind, error ? 'blocked' : 'pending', error, this.store.memory.get(scopeId)!.connectionId, Date.now(), Date.now());
        return batchId;
    }
    /** The manifest already fixes the owner, turn order and source positions. Keep at most one
     * turn of source bodies plus the current outgoing batch in the automatic upload path. */
    *sessionHistoryBatches(scopeId: string, spaceId: string, nativeSessionId: string, catalog: Iterable<HistoryRecord>) {
        const scope = this.store.memory.get(scopeId);
        const log = (reason: string) => this.store.uploads.report(reason,{scopeId,nativeSessionId,spaceIds:[spaceId]});
        if (!scope) return log('project_unresolved');
        if (!scope.spaceIds.includes(spaceId)) return log('binding_inactive');
        if (!this.store.matchesConnection(scope.connectionId)) return log('connection_changed');
        if (this.store.revokedSession(scope.agentType, nativeSessionId)) return log('session_revoked');
        const owner = this.store.row(`SELECT id FROM sessions WHERE agentType=? AND nativeSessionId=?
            AND (objectId=? OR EXISTS(SELECT 1 FROM turns WHERE sessionId=sessions.id AND scopeId=?))`,
            scope.agentType,nativeSessionId,scopeId,scopeId);
        if (!owner) {
            log(this.store.row('SELECT 1 FROM sessions WHERE agentType=? AND nativeSessionId=?',scope.agentType,nativeSessionId)
                ? 'session_project_mismatch' : 'session_missing');
            for (const record of catalog) {
                if (!this.store.isExpiredSource(scope.agentType, record.nativeSessionId, record.sourceId)) throw new Error('所选历史会话缺少本地轨迹');
            }
            return;
        }
        const binding = this.store.row('SELECT boundAt FROM bindings WHERE objectId=? AND connectionId=? AND spaceId=?',
            scopeId, scope.connectionId, spaceId);
        if (binding) yield* this.packHistory(scopeId, String(owner.id), spaceId, binding.boundAt,
            this.selectedTurnMessages(String(owner.id), nativeSessionId, catalog, String(binding.boundAt)));
    }

    private historicalTurnAllowed(sessionId: string, turnId: string, cutoff: string) {
        const turn = this.store.row(`SELECT u.completedAt,r.captureStatus FROM turns u
            LEFT JOIN codex_rounds r ON r.conversationId=u.id LEFT JOIN local_turn_state l ON l.conversationId=u.id
            WHERE l.captureStatus IS NOT 'incomplete' AND l.outcome IS NULL AND (r.executionStatus IS NULL OR r.executionStatus='completed') AND u.id=? AND u.sessionId=?`,turnId,sessionId);
        return !!turn && (!turn.captureStatus || turn.captureStatus === 'complete')
            && Date.parse(String(turn.completedAt)) <= Date.parse(cutoff);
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
            let row = trace.get(sessionId, record.sourceId) as Row | undefined;
            if (!row && record.replay && this.store.isExpiredRecord(agentType,record.nativeSessionId,record.replay)) {
                row = {...record.replay,sessionId,sourceId:record.sourceId,raw:readTrace({...record.replay}).raw};
                if (agentType === 'codex-cli') row.canonicalSourceId = record.sourceId.slice('codex:v2:'.length);
                const sourceId = row.canonicalSourceId ?? row.sourceId;
                row.replayKey = sourceMessageId({...row,sourceId});
            }
            if (!row && this.store.isExpiredSource(agentType, record.nativeSessionId, record.sourceId)) continue;
            if (!row || !row.conversationId || (record.nativeSessionId !== nativeSessionId && record.nativeSessionId !== row.originSessionId))
                throw new Error('所选历史消息的会话或轮次已变化');
            if (turn.length && turn[0]!.conversationId !== row.conversationId) {
                yield project();
                turn = [];
            }
            turn.push({ ...row, nativeSessionId, sourceId: this.store.nativeSourceId(String(row.canonicalSourceId ?? row.sourceId)), message: row.replayKey ? row.message : JSON.parse(row.message) });
        }
        if (turn.length) yield project();
    }

    private *packHistory(scopeId: string, sessionId: string, spaceId: string, boundAt: unknown, groups: Iterable<Row[]>) {
        const scope = this.store.memory.get(scopeId);
        if (!scope || !this.store.matchesConnection(scope.connectionId)) return;
        const validBinding = () => typeof boundAt === 'string' && this.store.matchesConnection(scope.connectionId)
            && this.store.row('SELECT boundAt FROM bindings WHERE objectId=? AND connectionId=? AND spaceId=?', scopeId, scope.connectionId, spaceId)?.boundAt === boundAt;
        const remaining = (row: Row) => this.pendingRow(row,scope.connectionId,spaceId,'history');
        let batch: Row[] = [];
        let sliceStart = performance.now();
        let firstGroup = true;
        for (const projected of groups) {
            const budget = this.budget(sessionId, spaceId);
            // Yield between turns when scanning a long manifest of already-covered or short turns.
            if (!firstGroup && performance.now() - sliceStart >= 16) {
                yield 0;
                sliceStart = performance.now();
            }
            firstGroup = false;
            if (!validBinding()) return;
            const turnId = projected[0]?.conversationId;
            if (!turnId || typeof boundAt !== 'string') continue;
            if (this.store.session(sessionId,String(turnId))?.objectId !== scopeId) {
                this.store.uploads.report('history_session_mismatch',{sessionId,turnId:String(turnId),scopeId,spaceIds:[spaceId]});
                continue;
            }
            if (!this.store.uploads.history(String(turnId),scope.connectionId,spaceId,boundAt)) continue;
            const pending: (Row & {message:Message})[] = this.projectCalls(projected, budget).flatMap(remaining);
            // A temporary body must be independently disposable on acceptance or unbind.
            for (let start = 0, end = 0; start < pending.length; start = end) {
                while (end < pending.length && !!pending[end]!.replayKey === !!pending[start]!.replayKey) end++;
                for (const part of splitUploadRows(pending.slice(start,end), budget)) {
                    if (!validBinding()) return;
                    if (batch.length && (!!batch[0]!.replayKey !== !!part[0]!.replayKey || budget.tokens([...batch, ...part].map(row => row.message)) > budget.limit)) {
                        yield* this.queueHistoryPart(scopeId, sessionId, scope.baseUrl, spaceId, batch, validBinding, remaining);
                        batch = [];
                    }
                    batch.push(...part);
                }
            }
        }
        if (batch.length && validBinding()) yield* this.queueHistoryPart(scopeId, sessionId, scope.baseUrl, spaceId, batch, validBinding, remaining);
    }
    private *queueHistoryPart(scopeId: string, sessionId: string, baseUrl: string, spaceId: string, rows: Row[],
        validBinding: () => boolean, remaining: (row: Row) => (Row & {message:Message})[]): Generator<string | number> {
        while (true) {
            if (!validBinding()) return;
            // Live deliveries can cover buffered rows while a preceding history batch is in flight.
            const exists = this.store.db.prepare('SELECT 1 FROM traces WHERE id=?');
            rows = rows.flatMap(row => row.replayKey || exists.get(Number(row.id)) ? remaining(row) : []);
            if (rows.length && this.budget(sessionId,spaceId).tokens(rows.map(row=>row.message)) > this.store.uploadMaxTokens) {
                for (const part of splitUploadRows(rows as (Row & {message:Message})[],this.budget(sessionId,spaceId)))
                    yield* this.queueHistoryPart(scopeId, sessionId, baseUrl, spaceId, part, validBinding, remaining);
                return;
            }
            if (!rows.length) return;
            const bytes = Buffer.byteLength(JSON.stringify(rows.map(row => row.message)));
            if (this.canQueue(1,bytes)) break;
            yield bytes;
        }
        let id: string;
        if (rows[0]?.replayKey && this.store.memory.get(scopeId)?.agentType === 'codex-cli') {
            for (const row of rows) {
                const range = uploadFragment(row.message);
                if (range && row.message.role === 'user') range.codexInputChecked = true;
            }
        }
        this.store.db.exec('SAVEPOINT history_part');
        try {
            id = this.queue(scopeId,sessionId,baseUrl,spaceId,rows,'history')!;
            this.store.db.exec('RELEASE history_part');
        } catch (error) { this.store.db.exec('ROLLBACK TO history_part; RELEASE history_part'); throw error; }
        yield id;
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
            // Freeze only destinations that could have received this version of a shared body.
            const deliveries = this.store.rows('SELECT * FROM batch_deliveries WHERE batchId=?', batch.id);
            const covered = deliveries.filter(d=>d.acceptanceUnknown || ['accepted','completed','processing-failed','sending'].includes(String(d.status)));
            const reserved = covered.length > 0;
            const targets = covered.length === deliveries.length ? null : JSON.stringify(covered.map(d=>[d.connectionId,d.spaceId]));
            if (surviving.size || reserved) {
                if (batch.status === 'deferred' && !batch.messages.length) continue;
                const sources = this.sourceRows(batch);
                const selected = new Set(linked.map(link => Number(link.traceId)));
                const projected = this.store.uploadTraces(batch.sessionId, sources.map((source): Row => ({
                    ...source, message: JSON.parse(String(source.message)), sourceId: source.canonicalSourceId ?? source.sourceId,
                })), 'receipt').filter(source => selected.has(Number(source.id))).flatMap(row => receiptLayout(row,batch.messages));
                // A split history batch can contain only some projections of a
                // surviving trace. Preserve the occurrences and order actually sent.
                for (const [index, message] of this.matchMessages(projected, batch.messages, true)) {
                    const source = projected[index]!;
                    if (surviving.has(Number(source.id))) retained.push(message);
                    else if (reserved && source.conversationId && source.sourceId) {
                        // Matching normalizes field order and legacy IDs. Hash the equivalent projection,
                        // never a corrected body that differs from what the destination received.
                        const exact = !uploadFragment(message) && this.matchMessages([source],[message]).size;
                        this.rememberReceipt(batch.id,source,exact ? source.message : message,targets);
                    }
                }
                if (retained.length && retained.length === batch.messages.flatMap(message => uploadMessages(message)).length) continue;
            }
            this.store.db.prepare('UPDATE batches SET messages=?,messageTraceIds=NULL WHERE id=?').run(JSON.stringify(retained), batch.id);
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
    // A rename must not hide an uncertain upload for the same connection and binding.
    private reviewQuery() {
        return `FROM batch_deliveries d JOIN batches b ON b.id=d.batchId AND b.connectionId=d.connectionId
            JOIN bindings target ON target.objectId=b.objectId AND target.connectionId=d.connectionId AND target.spaceId=d.spaceId
            JOIN sessions s ON s.id=b.sessionId AND (s.objectId=b.objectId OR EXISTS(
                SELECT 1 FROM turns u WHERE u.sessionId=s.id AND u.scopeId=b.objectId))
            WHERE d.status='blocked' AND d.acceptanceUnknown=1 AND d.connectionId=?`;
    }
    reviewCount() {
        return Number(this.store.row('SELECT COUNT(*) n '+this.reviewQuery(),this.store.connectionId())!.n);
    }
    reviews(page = 1) {
        if (!Number.isSafeInteger(page) || page < 1) throw new Error('无效页码');
        const connectionId = this.store.connectionId();
        const size = 20;
        const total = this.reviewCount();
        page = Math.min(page,Math.max(1,Math.ceil(total/size)));
        const rows = this.store.rows(`SELECT d.batchId,d.connectionId,d.spaceId,d.kind,d.error,d.enqueuedAt,d.userId,s.agentType,b.sessionId,b.messages
            ${this.reviewQuery()} ORDER BY d.enqueuedAt,d.rowid LIMIT ? OFFSET ?`,connectionId,size,(page-1)*size);
        const items = rows.map(({messages,userId: savedUserId,...row}) => {
            const userId = typeof savedUserId === 'string' ? savedUserId : undefined;
            const body = JSON.parse(String(messages)) as Message[];
            const sessionId = String(row.sessionId), spaceId = String(row.spaceId);
            const references = this.request(sessionId,spaceId,body,userId).messages.map(({id,chat_time,role}) => ({id,chat_time,role}));
            return {...row,batchId:String(row.batchId),sessionId,spaceId,messageCount:body.length,references,
                tokens:this.budget(sessionId,spaceId,userId).tokens(body)};
        });
        return {items,page,size,total};
    }
    resolveReview(input: Row) {
        const {batchId,spaceId,connectionId,decision} = input;
        if (!['received','retry'].includes(decision) || typeof batchId !== 'string' || typeof spaceId !== 'string'
            || connectionId !== this.store.connectionId()) throw new Error('无效的批次核对请求');
        const config = this.store.config?.value;
        this.store.db.exec('SAVEPOINT review_delivery');
        let queued = 0;
        try {
            const current = this.store.row(`SELECT d.*,b.objectId,b.sessionId,target.boundAt,target.captureStartsAt
                ${this.reviewQuery()} AND d.batchId=? AND d.spaceId=?`,connectionId,batchId,spaceId);
            if (!current) throw new Error('该批次已处理或绑定已变更，请刷新');
            if (decision === 'received') {
                this.update(current,{status:'completed',processingStatus:'manually-confirmed',error:null});
            } else {
                const session = this.store.session(String(current.sessionId))!;
                const scope = this.store.uploads.authorized(session,String(current.objectId),batchId);
                if (!config || config.paused || connectionError(config) || !scope || scope.id !== current.objectId
                    || scope.connectionId !== connectionId || !this.store.memory.configured(session.agentType))
                    throw new Error('当前连接、Agent 或项目状态不允许重传');
                const batch = this.store.batch(batchId)!;
                const replay = this.replayRows(batch);
                const snapshot = this.snapshotRows(batch);
                const rows = snapshot ?? (replay.length ? replay : this.rowsForBatch(batch));
                if (replay.length && Number(current.enqueuedAt) + retentionMs <= Date.now()) throw new Error('批次原始轨迹已过期');
                const frozen = snapshot ?? this.frozenRows(batch,rows);
                if (!frozen.length)
                    throw new Error('批次原始轨迹缺失或已排除');
                if (current.kind === 'live' ? this.uploadPause(batch,rows)
                    || !this.store.creation.liveRowsAllowed(session.id,spaceId,scope.baseUrl,rows)
                    || frozen.some(row => !this.admitted(row,scope.id,String(current.captureStartsAt ?? current.boundAt),this.store.creation.granted(session.id,String(row.conversationId),spaceId)))
                    : frozen.some(row => !this.historicalTurnAllowed(session.id,String(row.conversationId),String(current.boundAt))))
                    throw new Error('批次已不在允许上传的范围');
                // Release only this reservation. Other accepted, queued and uncertain parts still count.
                this.update(current,{status:'cancelled',processingStatus:'manually-rejected'});
                this.recordLateRejection(current);
                const budget = this.budget(session.id,spaceId);
                // Restrict the original selection to messages still uploadable in their full turn.
                const selected = replay.length ? frozen : this.uploadableSelection(batch, frozen);
                const pending = this.projectCalls(selected,budget).flatMap(row =>
                    this.pendingRow(row,connectionId,spaceId,'live'));
                const parts = splitUploadRows(pending,budget);
                if (!this.queueParts(current,parts)) throw new Error('上传队列已满，请稍后重试');
                queued = parts.length;
            }
            this.store.diagnostic('UPLOAD_REVIEW '+JSON.stringify({batchId,spaceId,connectionId,decision,queued}));
            this.store.db.exec('RELEASE review_delivery');
        } catch (error) { this.store.db.exec('ROLLBACK TO review_delivery; RELEASE review_delivery'); throw error; }
        if (queued) this.store.onUploadQueued?.();
        return {queued};
    }
    private queueParts(current: Row, parts: Row[][]) {
        const bytes = parts.reduce((sum, part) => sum + Buffer.byteLength(JSON.stringify(part.map(row => row.message))), 0);
        if (!this.canQueue(parts.length,bytes)) return false;
        for (const part of parts) {
            const id = this.queue(String(current.objectId), String(current.sessionId), String(current.baseUrl), String(current.spaceId), part, String(current.kind));
            if (id && part[0]?.replayKey) this.store.db.prepare('UPDATE batch_deliveries SET enqueuedAt=? WHERE batchId=?').run(current.enqueuedAt,id);
        }
        return true;
    }
    /** Optional finite recovery. Run before queue restoration and on the normal maintenance tick. */
    expireStalled(inFlight: string | null = null) {
        const { db } = this.store;
        const boundary = shiftCalendarMonths(new Date(), -historyLimits.months);
        const cutoff = boundary.toISOString();
        db.exec('BEGIN IMMEDIATE');
        try {
            // A child may have been enqueued much later than its frozen selection.
            const overdue = this.store.rows(`SELECT d.* FROM batch_deliveries d
                WHERE d.batchId IS NOT ? AND d.status<>'sending'
                AND (d.acceptanceUnknown=1 OR d.status IN ('pending','blocked','failed','deferred')
                    OR (d.status='accepted' AND nullif(trim(d.taskId),'') IS NULL))
                AND (d.enqueuedAt<? OR EXISTS(SELECT 1 FROM auto_history_jobs j
                    JOIN bindings b ON b.objectId=j.scopeId AND b.spaceId=j.spaceId AND b.connectionId=d.connectionId
                    WHERE j.batchId=d.batchId AND j.spaceId=d.spaceId AND j.cutoff<? AND d.kind='history'))`,
                inFlight,boundary.getTime(),cutoff);
            let unknown = 0;
            for (const delivery of overdue) {
                if (delivery.acceptanceUnknown) {
                    unknown++;
                    db.prepare('UPDATE batch_deliveries SET acceptanceUnknown=0 WHERE batchId=? AND connectionId=? AND spaceId=?')
                        .run(String(delivery.batchId),String(delivery.connectionId),String(delivery.spaceId));
                }
                this.update(delivery,{status:'expired',error:delivery.acceptanceUnknown
                    ? '上传结果未知，已超过三个月核对期，不自动重发' : '上传任务已超过三个月恢复期'});
            }
            if (unknown) this.store.diagnostic(`${unknown} 项上传结果未知，已超过三个月核对期，不自动重发`);
            const jobs = db.prepare(`DELETE FROM auto_history_jobs WHERE cutoff<?
                AND (? IS NULL OR batchId IS NOT ?)`).run(cutoff,inFlight,inFlight);
            db.prepare(`UPDATE batches AS b SET status='expired',messages='[]',messageTraceIds=NULL
                WHERE coalesce((SELECT claimedAt FROM local_turn_state WHERE conversationId=b.conversationId),b.createdAt)<?
                AND status IN ('pending','blocked','deferred','failed')
                AND NOT EXISTS(SELECT 1 FROM batch_deliveries WHERE batchId=b.id)`).run(cutoff);
            // [] is an existing, closed claim. NULL would authorize a fresh projection.
            db.prepare(`UPDATE local_turn_state AS l SET uploadTargets='[]'
                WHERE (claimedAt IS NULL OR claimedAt<?) AND json_array_length(uploadTargets)>0 AND json_extract(uploadTargets,'$[0].history') IS NULL
                AND EXISTS(SELECT 1 FROM traces WHERE conversationId=l.conversationId AND isLive=1 AND batchId IS NULL)
                AND NOT EXISTS(SELECT 1 FROM traces WHERE conversationId=l.conversationId AND createdAt>=?)
                AND NOT EXISTS(SELECT 1 FROM turns WHERE id=l.conversationId AND completedAt>=?)
                AND NOT EXISTS(SELECT 1 FROM batches WHERE conversationId=l.conversationId
                    AND status IN ('pending','sending','deferred'))`).run(cutoff,cutoff,cutoff);
            db.exec('COMMIT');
            return jobs.changes>0;
        } catch (error) { db.exec('ROLLBACK'); throw error; }
    }
    expire() {
        for (const delivery of this.store.rows("SELECT * FROM batch_deliveries WHERE status IN ('blocked','failed') AND acceptanceUnknown=0 AND enqueuedAt<=? ORDER BY enqueuedAt LIMIT 100", Date.now() - retentionMs))
            this.update(delivery, { status: 'expired', error: '上传任务已超过 7 天，已过期' });
    }
    nextRun(statuses: readonly string[] = ['pending']): number | undefined {
        const expiry = this.store.row("SELECT MIN(enqueuedAt) AS time FROM batch_deliveries WHERE status IN ('blocked','failed') AND acceptanceUnknown=0")?.time;
        let next = expiry === null || expiry === undefined ? undefined : Number(expiry) + retentionMs;
        const config = this.store.config?.value;
        if (!statuses.length || config && (config.paused || connectionError(config))) return next;
        const due = this.store.row(`SELECT MIN(d.nextRunAt) AS time FROM batch_deliveries d JOIN batches b ON b.id=d.batchId
JOIN bindings binding ON binding.objectId=b.objectId AND binding.connectionId=d.connectionId AND binding.spaceId=d.spaceId
WHERE d.status IN (${statuses.map(() => '?').join(',')}) AND b.connectionId=d.connectionId AND (? IS NULL OR d.connectionId=?)
AND NOT space_suspended(d.spaceId)
AND (d.status<>'accepted' OR NULLIF(TRIM(d.taskId),'') IS NOT NULL)
`, ...statuses, config ? this.store.connectionId() : null, config ? this.store.connectionId() : null)?.time;
        if (due !== null && due !== undefined) next = Math.min(next ?? Infinity, Number(due));
        return next;
    }
    private due(status: 'pending' | 'accepted', limit = 20): Row[] {
        const config = this.store.config?.value;
        if (config && (config.paused || connectionError(config))) return [];
        return this.store.rows(`SELECT d.*,b.sessionId,b.objectId,b.messages FROM batch_deliveries d JOIN batches b ON b.id=d.batchId
JOIN bindings binding ON binding.objectId=b.objectId AND binding.connectionId=d.connectionId AND binding.spaceId=d.spaceId
WHERE d.status=? AND d.nextRunAt<=? AND b.connectionId=d.connectionId AND (? IS NULL OR d.connectionId=?)
AND NOT space_suspended(d.spaceId)
AND (d.status<>'accepted' OR NULLIF(TRIM(d.taskId),'') IS NOT NULL)
ORDER BY CASE WHEN d.status='pending' AND d.kind='live' THEN 0 ELSE 1 END,d.nextRunAt,d.enqueuedAt,b.rowid LIMIT ?`, status, Date.now(), config ? this.store.connectionId() : null, config ? this.store.connectionId() : null, limit) as Row[];
    }
    pending() { return this.due('pending'); }
    nextPending() { return this.due('pending', 1)[0]; }
    authorized(delivery: Row) {
        const session = this.store.session(String(delivery.sessionId));
        const scope = session && this.store.uploads.authorized(session,String(delivery.objectId),String(delivery.batchId));
        const target = String(delivery.spaceId);
        if (this.store.suspendedSpaces.has(target)) {
            this.report(delivery,'space_suspended');
            return false;
        }
        if (scope && scope.connectionId === delivery.connectionId && scope.spaceIds.includes(target)) {
            // Unverified legacy links may describe an ancestor of the actual working directory.
            if (session.objectId !== scope.id || session.parentNativeSessionId || sidebarAgent(scope.agentType) || session.cwd === scope.root
                || this.store.row('SELECT 1 FROM projects WHERE id=? AND directoryKey IS NOT NULL',scope.projectId)) return true;
        }
        const reason = !session ? 'session_missing' : session.objectId !== delivery.objectId ? 'session_project_mismatch'
            : !this.store.memory.configured(session.agentType) ? 'agent_disconnected'
            : this.store.revokedSession(session.agentType,session.nativeSessionId) ? 'session_revoked'
            : !this.store.matchesConnection(String(delivery.connectionId)) ? 'connection_changed' : scope && scope.spaceIds.includes(target) ? 'session_project_mismatch' : 'binding_inactive';
        this.report(delivery,reason);
        return false;
    }
    report(delivery: Row, reason: string) {
        this.store.uploads.report(reason,{sessionId:String(delivery.sessionId),batchId:String(delivery.batchId),
            scopeId:String(delivery.objectId),spaceIds:[String(delivery.spaceId)],connectionId:String(delivery.connectionId),
            status:String(delivery.status),attempts:Number(delivery.attempts)});
    }
    ready(delivery: Row): Row | undefined {
        const current = this.store.row(`SELECT d.*,b.sessionId,b.objectId,b.messages FROM batch_deliveries d JOIN batches b ON b.id=d.batchId
WHERE d.batchId=? AND d.connectionId=? AND d.spaceId=? AND d.status='pending'`, delivery.batchId, delivery.connectionId, delivery.spaceId) as Row | undefined;
        if (!current) return;
        if (this.store.suspendedSpaces.has(String(current.spaceId))) {
            this.report(current,'space_suspended');
            return;
        }
        if (Number(current.attempts) > 0 && Number(current.acceptanceUnknown) > 0) {
            this.report(current,'acceptance_unknown');
            this.update(current, { status: 'blocked', error: '此前上传结果待核对；已停止自动重试并保留原快照' });
            return undefined;
        }
        const config = this.store.config?.value;
        const scope = this.store.memory.get(String(current.objectId));
        if (scope && !this.store.memory.configured(scope.agentType)) {
            this.report(current,'agent_disconnected');
            this.update(current, { status: 'cancelled', error: 'Agent 接入已断开' });
            return undefined;
        }
        if (Number(current.nextRunAt) > Date.now() || config && (config.paused || connectionError(config))) return;
        if (!this.store.matchesConnection(String(current.connectionId))) {
            this.report(current,'connection_changed');
            return;
        }
        if (!this.authorized(current)) {
            this.update(current,{status:'cancelled',error:'会话所属项目与上传目标不一致，保留原快照'});
            return;
        }
        const batch = this.store.batch(current.batchId)!;
        if (batch.connectionId !== current.connectionId) {
            this.report(current,'connection_changed');
            return;
        }
        const automatic = current.kind === 'history'
            && this.store.row("SELECT 1 FROM sqlite_master WHERE type='table' AND name='auto_history_jobs'")
            && this.store.row('SELECT cutoff FROM auto_history_jobs WHERE batchId=?',current.batchId);
        // Automatic snapshots index exactly the selected source traces when they are written.
        const replay = current.kind === 'history' ? this.replayRows(batch) : [];
        const wholeTurn = current.kind === 'live' && !current.attempts && batch.conversationId;
        const snapshot = automatic ? undefined : this.snapshotRows(batch);
        let rows: Row[];
        if (snapshot) rows = snapshot;
        else if (replay.length) rows = replay;
        else if (automatic) rows = this.store.rows(`SELECT DISTINCT t.sessionId,t.conversationId FROM batch_traces bt
            JOIN traces t ON t.id=bt.traceId WHERE bt.batchId=?`,batch.id);
        else rows = wholeTurn ? orderCaptured(this.sourceRows(batch)) : this.rowsForBatch(batch);
        if (current.kind === 'live' && this.uploadPause(batch, rows)) {
            this.update(current, { status: 'cancelled' });
            return undefined;
        }
        if (current.kind === 'live' && !this.store.creation.liveRowsAllowed(batch.sessionId, String(current.spaceId), String(current.baseUrl), rows)) {
            this.update(current, { status: 'cancelled' }); return undefined;
        }
        const budget = this.budget(batch.sessionId, String(current.spaceId), current.userId ?? undefined);
        const keep = !current.attempts && this.rejectedResults(batch, current);
        let retained = keep && (snapshot ?? this.frozenRows(batch, automatic && !replay.length ? this.rowsForBatch(batch) : rows)).filter(keep);
        // Legacy whole turns lack a message map. Only rebuild them before the first attempt.
        // Repack this destination independently. Other destinations keep their frozen receipts.
        if (wholeTurn) {
            const binding = this.store.row('SELECT COALESCE(captureStartsAt,boundAt) AS captureStart FROM bindings WHERE objectId=? AND spaceId=? AND baseUrl=?', current.objectId, current.spaceId, current.baseUrl);
            const projected = snapshot ?? this.projectSources(batch, rows);
            const trigger = this.store.creation.granted(batch.sessionId,wholeTurn,String(current.spaceId));
            if (!projected.length || !binding || !projected.every(row=>this.admitted(row,String(current.objectId),String(binding.captureStart),trigger))) {
                this.update(current, { status: 'cancelled' });
                return undefined;
            }
            if (!snapshot) {
                retained = keep ? projected.filter(keep) : projected;
                this.indexBatch(batch, projected);
            }
        }
        if (scope?.agentType === 'codex-cli' && batch.messages.some(m => m.role === 'user'
            && (uploadFragment(m) || typeof m.content === 'string' && withoutHostContext(m.content) !== m.content))) {
            const frozen = retained || snapshot || (automatic && this.snapshotRows(batch))
                || this.frozenRows(batch, automatic && !replay.length ? this.rowsForBatch(batch) : rows);
            retained = this.codexSelection(batch, frozen);
        }
        const changed = retained && !isDeepStrictEqual(retained.map(row => row.message), batch.messages);
        if (changed || budget.tokens(batch.messages) > budget.limit) {
            if (Number(current.attempts) > 0) {
                this.update(current, {status:'blocked',error:changed ? '旧请求含宿主上下文，保留已尝试的原快照待核对'
                    : '当前配置容量小于已尝试请求；保留原快照，请恢复容量后核对'});
                return undefined;
            }
            if (scope?.agentType === 'codex-cli' && retained && !retained.length) {
                this.update(current, {status:'cancelled',error:null});
                return;
            }
            // The automatic job owns the ordered manifest and can regenerate this unsent
            // batch in source order, including recovered per-message times.
            if (automatic && !changed && !replay.length) {
                this.update(current, {status:'cancelled',error:null});
                return undefined;
            }
            this.store.db.exec('SAVEPOINT repack');
            try {
                this.update(current, {status:'cancelled',error:null});
                const lastRow = Number(this.store.row('SELECT MAX(rowid) AS id FROM batch_deliveries')?.id ?? 0);
                const frozen = retained || snapshot || this.frozenRows(batch, rows);
                const parts = splitUploadRows(this.projectCalls(frozen, budget), budget);
                if (!this.queueParts(current,parts)) {
                    this.store.db.exec('ROLLBACK TO repack; RELEASE repack');
                    this.update(current, {nextRunAt: Date.now() + 60000});
                    return undefined;
                }
                this.store.db.prepare('UPDATE batch_deliveries SET enqueuedAt=? WHERE rowid>?').run(Number(current.enqueuedAt), lastRow);
                this.store.db.exec('RELEASE repack');
            } catch (error) { this.store.db.exec('ROLLBACK TO repack; RELEASE repack'); throw error; }
            const replacement = this.pending().find(row => row.objectId === current.objectId && row.spaceId === current.spaceId && row.sessionId === current.sessionId);
            return replacement ? this.ready(replacement) : undefined;
        }
        const excluded = automatic && rows.some(row => !this.historicalTurnAllowed(String(row.sessionId),String(row.conversationId),String(automatic.cutoff)));
        if (excluded) {
            this.update(current, { status: 'cancelled' }); return undefined;
        }
        return current;
    }
    isPending(delivery: Row) {
        return !!this.store.row("SELECT 1 FROM batch_deliveries WHERE batchId=? AND connectionId=? AND spaceId=? AND status IN ('pending','sending')", delivery.batchId, delivery.connectionId, delivery.spaceId);
    }
    recordLateRejection(delivery: Row) {
        this.store.db.prepare(`UPDATE batch_deliveries SET acceptanceUnknown=0
            WHERE batchId=? AND connectionId=? AND spaceId=? AND status IN ('cancelled','expired','blocked','skipped')`)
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
        const { db } = this.store;
        db.exec('SAVEPOINT delivery_update');
        try {
            this.updateTargetAndBatch(delivery, values, fields);
            db.exec('RELEASE delivery_update');
        } catch (error) {
            if (db.isTransaction) db.exec('ROLLBACK TO delivery_update; RELEASE delivery_update');
            throw error;
        }
    }
    private updateTargetAndBatch(delivery: Row, values: Row, fields: string[]) {
        // Keep certainty independent of scheduling state across cancellation, expiry, and rebinding.
        const certainty = values.status === 'sending' ? ',acceptanceUnknown=1'
            : ['pending','failed','accepted','completed','processing-failed'].includes(values.status) ? ',acceptanceUnknown=0' : '';
        const accepted = ['accepted','completed','processing-failed'].includes(values.status);
        const timestamp = accepted ? ',acceptedAt=coalesce(acceptedAt,?)' : '';
        this.store.db.prepare(`UPDATE batch_deliveries SET ${fields.map(field => field + '=?').join(',')}${certainty}${timestamp} WHERE batchId=? AND connectionId=? AND spaceId=?`)
            .run(...fields.map(field => field === 'memoryIds' && Array.isArray(values[field]) ? JSON.stringify(values[field]) : values[field]), ...(accepted ? [Date.now()] : []), delivery.batchId, delivery.connectionId, delivery.spaceId);
        const rows = this.store.rows('SELECT * FROM batch_deliveries WHERE batchId=?', delivery.batchId) as Row[];
        const received = rows.every(row => ['accepted', 'completed', 'processing-failed'].includes(row.status));
        const status = rows.every(row => row.status === 'skipped') ? 'skipped' : rows.every(row => row.status === 'cancelled') ? 'cancelled' : rows.every(row => ['completed','skipped'].includes(row.status)) ? 'completed' : received ? rows.some(row => row.status === 'processing-failed') ? 'processing-failed' : 'accepted'
            : rows.some(row => row.status === 'pending' || row.status === 'sending') ? 'pending' : rows.some(row => row.status === 'blocked') ? 'blocked' : rows.some(row => row.status === 'expired') ? 'expired' : 'failed';
        this.store.updateBatch(delivery.batchId, { status, uploaded: received, attempts: Math.max(...rows.map(row => Number(row.attempts))),
            spaceIds: rows.map(row => String(row.spaceId)), taskId: rows.length === 1 ? rows[0]!.taskId : null,
            processingStatus: rows.length === 1 ? rows[0]!.processingStatus : null, error: rows.find(row => row.error)?.error ?? null });
    }
}
