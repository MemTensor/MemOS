import { setImmediate as yieldToIO } from 'node:timers/promises';
import { Worker } from 'node:worker_threads';
import type { CodexCaptureOptions } from './codex-capture.ts';
import type { HistoryReadRequest } from './history-reader.ts';
import type { Store } from '../storage/store.ts';
import { retentionMs, type Deliveries, type HistoryRecord, type UploadTarget } from '../storage/deliveries.ts';
import type { HistoryService, SelectedHistoryTurn } from './history.ts';

interface Job {
    id: number; scopeId: string; spaceId: string; cutoff: string; windowStart: string; turnLimit: number;
    phase: string; acceptanceUnknown: number; deliveryStatus: string | null; deliveryError: string | null; waitingBytes: number;
}

/** SQLite owns the selection and last enqueued batch. A session iterator is only a read cache. */
export class AutomaticHistory {
    private store: Store;
    private history: HistoryService;
    private deliveries: Deliveries;
    private closed = false;
    private reader?: Worker;
    private retiring = new Set<Promise<number>>();
    private current?: Job;
    private options: CodexCaptureOptions & {home?: string};
    private sessions = new Map<number, {position: number; steps: Generator<string | number>; missing: number; startedAt: number}>();

    constructor(store: Store, history: HistoryService, deliveries: Deliveries, options: CodexCaptureOptions & {home?: string}) {
        this.options = options;
        this.store = store;
        this.history = history;
        this.deliveries = deliveries;
        store.db.exec(`
            CREATE TABLE IF NOT EXISTS auto_history_jobs (
                id INTEGER PRIMARY KEY AUTOINCREMENT, scopeId TEXT NOT NULL, spaceId TEXT NOT NULL,
                cutoff TEXT NOT NULL, windowStart TEXT NOT NULL, turnLimit INTEGER NOT NULL,
                phase TEXT NOT NULL DEFAULT 'scan', batchId TEXT, waitingBytes INTEGER NOT NULL DEFAULT 0,
                skippedTurns INTEGER NOT NULL DEFAULT 0, skippedMessages INTEGER NOT NULL DEFAULT 0, error TEXT,
                UNIQUE(scopeId,spaceId), FOREIGN KEY(scopeId,spaceId) REFERENCES bindings(objectId,spaceId) ON DELETE CASCADE
            );
            CREATE TABLE IF NOT EXISTS auto_history_sessions (
                jobId INTEGER NOT NULL REFERENCES auto_history_jobs(id) ON DELETE CASCADE,
                position INTEGER NOT NULL, turns TEXT NOT NULL, PRIMARY KEY(jobId,position)
            );
            CREATE TEMP TABLE auto_history_records (
                jobId INTEGER NOT NULL, page INTEGER NOT NULL, records TEXT NOT NULL, PRIMARY KEY(jobId,page)
            );
            UPDATE auto_history_jobs SET phase='upload',error=NULL WHERE phase='failed' AND EXISTS(
                SELECT 1 FROM batch_deliveries d JOIN bindings b ON b.connectionId=d.connectionId AND b.spaceId=d.spaceId
                WHERE d.batchId=auto_history_jobs.batchId AND d.spaceId=auto_history_jobs.spaceId AND b.objectId=auto_history_jobs.scopeId
                AND b.boundAt=auto_history_jobs.cutoff AND d.status='blocked' AND d.acceptanceUnknown=1)`);
    }
    private releaseReader() {
        const reader = this.reader;
        this.reader = undefined;
        if (!reader) return;
        const stopped = reader.terminate();
        this.retiring.add(stopped);
        void stopped.then(() => this.retiring.delete(stopped));
    }
    close() {
        this.closed = true; this.sessions.clear(); this.releaseReader();
        return this.retiring.size ? Promise.all(this.retiring) : undefined;
    }
    bindingChanged() {
        if (this.current && !this.valid(this.current)) {
            this.current = undefined;
            this.releaseReader();
        }
        for (const id of this.sessions.keys()) {
            if (!this.store.row('SELECT 1 FROM auto_history_jobs WHERE id=?',id)) this.clearSession(id);
        }
        if (!this.sessions.size && !this.current) this.releaseReader();
    }

    private read<T>(job: Job, selection: HistoryReadRequest['selection']): Promise<T> {
        const worker = this.reader ??= new Worker(new URL('./history-reader.ts', import.meta.url), {
            workerData: {path: this.store.db.location(), options: this.options}
        });
        return new Promise((resolve, reject) => {
            const finish = () => {
                worker.off('message', message);
                worker.off('error', failure);
                worker.off('exit', exit);
            };
            const message = (reply: {result: T; error?: string}) => {
                finish();
                if (reply.error) reject(new Error(reply.error)); else resolve(reply.result);
            };
            const failure = (error: Error) => {
                finish();
                if (this.reader === worker) this.releaseReader();
                reject(error);
            };
            const exit = () => failure(new Error('历史读取线程已停止'));
            worker.once('message', message).once('error', failure).once('exit', exit);
            worker.postMessage({jobId:job.id, scopeId:job.scopeId, cutoff:job.cutoff, selection} satisfies HistoryReadRequest);
        });
    }

    bind<T extends { scopeId: string } | { objectId: string }>(priorScope: string | undefined, spaceId: string, write: () => T, backfill = true): T {
        this.store.db.exec('BEGIN IMMEDIATE');
        try {
            const existing = priorScope && this.store.binding(priorScope)?.spaceIds.includes(spaceId);
            // Binding clears revocation markers. Remember each Agent's eligibility before the write.
            const excluded = new Set(this.store.rows(`SELECT a.id FROM project_agents a JOIN bindings b ON b.objectId=a.id
                WHERE b.spaceId IS NULL AND (a.revokedConnection IS NOT NULL OR b.connectionId<>?)`,
                this.store.connectionId()).map(row => row.id));
            const result = write();
            const scopeId = 'scopeId' in result ? result.scopeId : result.objectId;
            // The manifest filters individual turns. A new connection or a revoked
            // project still cannot acquire the old account's history.
            if (!existing && backfill && !excluded.has(scopeId)) {
                const binding = this.store.row('SELECT boundAt FROM bindings WHERE objectId=? AND spaceId=?', scopeId, spaceId)!;
                const window = this.store.config!.historyWindow(String(binding.boundAt));
                const scope = this.store.memory.get(scopeId)!;
                const members = this.store.memory.directory({id:scope.projectId}).map(peer => peer.id).filter(id => !excluded.has(id));
                this.store.db.prepare(`INSERT INTO auto_history_jobs(scopeId,spaceId,cutoff,windowStart,turnLimit)
                    SELECT objectId,spaceId,boundAt,?,? FROM bindings WHERE objectId IN (SELECT value FROM json_each(?))
                    AND spaceId=? AND connectionId=? AND boundAt=? ON CONFLICT(scopeId,spaceId) DO NOTHING`)
                    .run(window.from,window.limit,JSON.stringify(members),spaceId,scope.connectionId,window.cutoff);
            }
            this.store.db.exec('COMMIT');
            return result;
        } catch (error) { this.store.db.exec('ROLLBACK'); throw error; }
    }

    next(sendingTo?: UploadTarget): Job | undefined {
        if (this.closed) return;
        const candidates = this.store.rows(`SELECT j.*, d.acceptanceUnknown,d.status deliveryStatus,d.error deliveryError
            FROM auto_history_jobs j JOIN bindings b ON b.objectId=j.scopeId AND b.spaceId=j.spaceId AND b.boundAt=j.cutoff
            LEFT JOIN batch_deliveries d ON d.batchId=j.batchId AND d.spaceId=j.spaceId AND d.connectionId=b.connectionId
            WHERE b.connectionId=? AND j.phase IN ('scan','upload')
              AND (j.batchId IS NULL OR d.status NOT IN ('pending','sending'))
            ORDER BY j.id`, this.store.connectionId()) as unknown as Job[];
        if (!candidates.length || this.store.captureCapacity().status === 'stopped') return;
        // A rebind must observe the final receipt of a request already sent to the same destination.
        return candidates.find(job => this.valid(job) && !(job.scopeId === sendingTo?.scopeId && job.spaceId === sendingTo.spaceId)
            && this.deliveries.canQueue(1,job.waitingBytes));
    }

    private valid(job: Job) {
        if (this.closed || this.store.suspendedSpaces.has(job.spaceId)) return false;
        const scope = this.store.memory.get(job.scopeId);
        const issue = scope && this.store.directoryIssue(scope.projectId);
        if (issue) {
            this.store.uploads.report(issue,{scopeId:job.scopeId,spaceIds:[job.spaceId],jobId:job.id,status:job.phase});
            return false;
        }
        return !!scope && this.store.memory.configured(scope.agentType) && !this.store.config?.value.paused && !!this.store.row(`SELECT 1 FROM auto_history_jobs j JOIN bindings b
            ON b.objectId=j.scopeId AND b.spaceId=j.spaceId AND b.boundAt=j.cutoff
            WHERE j.id=? AND b.connectionId=?`,job.id,this.store.connectionId());
    }

    private async saveSelection(job: Job, turns: SelectedHistoryTurn[], skipped: number) {
        // While phase=scan these rows are unpublished. An interrupted scan replaces its partial manifest.
        this.store.db.prepare('DELETE FROM auto_history_sessions WHERE jobId=?').run(job.id);
        const insert = this.store.db.prepare('INSERT INTO auto_history_sessions(jobId,position,turns) VALUES(?,?,?)');
        let start = 0;
        while (start < turns.length) {
            if (!this.valid(job)) return;
            const sliceStart = performance.now();
            this.store.db.exec('BEGIN');
            try {
                do {
                    let end = start + 1;
                    while (end < turns.length && turns[end]!.sessionId === turns[start]!.sessionId) end++;
                    insert.run(job.id,start,JSON.stringify(turns.slice(start,end)));
                    start = end;
                } while (start < turns.length && performance.now() - sliceStart < 16);
                this.store.db.exec('COMMIT');
            } catch (error) { this.store.db.exec('ROLLBACK'); throw error; }
            if (start < turns.length) await yieldToIO();
        }
        if (this.valid(job)) this.store.db.prepare('UPDATE auto_history_jobs SET phase=?,skippedTurns=? WHERE id=?')
            .run(turns.length ? 'upload' : 'done',skipped,job.id);
    }

    expireSessions() {
        for (const [id,session] of this.sessions)
            if (session.startedAt <= Date.now() - retentionMs) this.clearSession(id);
    }
    private clearSession(id: number) {
        this.sessions.delete(id);
        this.store.db.prepare('DELETE FROM auto_history_records WHERE jobId=?').run(id);
    }

    private *sessionRecords(id: number): Generator<HistoryRecord> {
        // Fetch a page at a time without holding an open SQLite cursor across an upload.
        let page = -1;
        const read = this.store.db.prepare('SELECT page,records FROM auto_history_records WHERE jobId=? AND page>? ORDER BY page LIMIT 1');
        while (true) {
            const row = read.get(id,page);
            if (!row) return;
            page = Number(row.page);
            this.store.db.prepare('DELETE FROM auto_history_records WHERE jobId=? AND page=?').run(id,page);
            yield* JSON.parse(String(row.records)) as HistoryRecord[];
        }
    }

    private async prepareSession(job: Job, position: number, turns: SelectedHistoryTurn[]) {
        const assertActive = () => {
            if (this.current !== job || !this.valid(job)) throw new Error('历史读取已停止');
            this.store.requireCaptureSpace();
        };
        this.clearSession(job.id);
        const insert = this.store.db.prepare('INSERT INTO auto_history_records(jobId,page,records) VALUES(?,?,?)');
        let skipped = 0;
        const startedAt = Date.now();
        let firstRead = true;
        for (let start = 0; start < turns.length; start += 32) {
            const group = turns.slice(start,start + 32);
            const part = await this.history.materializeSelected(job.scopeId,group,job.cutoff,assertActive,async () => {
                const keys = group.filter(turn => !turn.localId).map(turn => turn.turnKey);
                if (!keys.length) return {turns:new Map(),snapshots:[]};
                const result = await this.read<Awaited<ReturnType<HistoryService['readSelectedSources']>>>(job,
                    {session:firstRead ? turns : undefined,keys});
                firstRead = false;
                return result;
            },true);
            assertActive();
            if (part.records.length) insert.run(job.id,start,JSON.stringify(part.records));
            skipped += part.skipped;
        }
        assertActive();
        const steps = this.deliveries.sessionHistoryBatches(job.scopeId,job.spaceId,turns[0]!.sessionId,this.sessionRecords(job.id));
        const session = {position,missing:skipped,steps,startedAt};
        this.sessions.set(job.id,session);
        return session;
    }

    async advance(job: Job) {
        await yieldToIO();
        if (!this.valid(job)) return;
        this.current = job;
        try {
            if (job.phase === 'scan') {
                const selection = await this.read<Awaited<ReturnType<HistoryService['selectTurns']>>>(job, {from:job.windowStart,limit:job.turnLimit});
                if (this.valid(job)) await this.saveSelection(job,selection.turns,selection.skipped);
                return;
            }
            if (['expired','failed','blocked','processing-failed'].includes(job.deliveryStatus ?? '')
                && !(job.deliveryStatus === 'blocked' && job.acceptanceUnknown))
                throw new Error(job.deliveryError || '历史批次上传未完成');
            if (job.deliveryStatus === 'cancelled') this.clearSession(job.id);
            const head = this.store.row('SELECT position FROM auto_history_sessions WHERE jobId=? ORDER BY position LIMIT 1',job.id);
            if (!head) {
                this.store.db.prepare("UPDATE auto_history_jobs SET phase='done',batchId=NULL WHERE id=?").run(job.id);
                return;
            }
            const position = Number(head.position);
            let session = this.sessions.get(job.id);
            if (session?.position !== position) {
                const manifest = this.store.row('SELECT turns FROM auto_history_sessions WHERE jobId=? AND position=?',job.id,position)!;
                const turns: SelectedHistoryTurn[] = JSON.parse(String(manifest.turns));
                session = await this.prepareSession(job,position,turns);
            }
            // queueHistoryPart uses a savepoint, so a crash cannot separate the batch from its job reference.
            this.store.db.exec('BEGIN IMMEDIATE');
            try {
                const part = session.steps.next();
                if (part.done) {
                    this.store.db.prepare('DELETE FROM auto_history_sessions WHERE jobId=? AND position=?').run(job.id,position);
                    this.store.db.prepare('UPDATE auto_history_jobs SET batchId=NULL,waitingBytes=0,skippedTurns=skippedTurns+? WHERE id=?').run(session.missing,job.id);
                    this.clearSession(job.id);
                } else if (typeof part.value === 'number') {
                    this.store.db.prepare('UPDATE auto_history_jobs SET batchId=NULL,waitingBytes=? WHERE id=?').run(part.value,job.id);
                } else {
                    this.store.db.prepare(`UPDATE auto_history_jobs SET batchId=?,waitingBytes=0,skippedMessages=skippedMessages+
                       (SELECT COUNT(*) FROM batch_traces t JOIN batch_deliveries d ON d.batchId=t.batchId
                        WHERE t.batchId=? AND d.status='skipped') WHERE id=?`).run(part.value,part.value,job.id);
                }
                this.store.db.exec('COMMIT');
            } catch (error) { this.store.db.exec('ROLLBACK'); throw error; }
        } catch (error) {
            this.clearSession(job.id);
            if (this.current === job && this.valid(job) && this.store.captureCapacity().status !== 'stopped') {
                this.store.uploads.report(job.phase === 'scan' ? 'history_scan_failed' : 'history_upload_failed',
                    {scopeId:job.scopeId,spaceIds:[job.spaceId],jobId:job.id,status:job.deliveryStatus ?? job.phase});
                this.store.db.prepare("UPDATE auto_history_jobs SET phase='failed',error=? WHERE id=?").run(error instanceof Error ? error.message : String(error),job.id);
            }
        } finally {
            this.current = undefined;
            if (!this.closed && !this.store.row("SELECT 1 FROM auto_history_jobs WHERE id=? AND phase IN ('scan','upload')", job.id))
                this.releaseReader();
        }
    }
}
