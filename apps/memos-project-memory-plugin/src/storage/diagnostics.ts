import { retentionMs } from './deliveries.ts';
import { createHash, randomUUID } from 'node:crypto';
import { chmodSync } from 'node:fs';
import type { DatabaseSync } from 'node:sqlite';
import { safeBusinessCode, type CloudFailure } from '../cloud/client.ts';

export interface CloudDiagnostic extends CloudFailure {
    id: string;
    createdAt: string;
    lastSeenAt: string;
    occurrences: number;
}
const endpoints = ['create/space', 'get/space', 'get/memory', 'search/memory', 'add/message', 'get/status',
    'get/message', 'list/space', 'extract/memory', 'add/feedback', 'delete/memory', 'rerank', 'chat',
    'create/knowledgebase', 'delete/knowledgebase', 'add/knowledgebase-file', 'get/knowledgebase-file',
    'delete/knowledgebase-file', 'ping', 'v1/ping/'];
export class CloudDiagnostics {
    private db: DatabaseSync;
    constructor(db: DatabaseSync, path?: string) {
        this.db = db;
        if (path === undefined) return;
        if (!db.prepare("SELECT 1 FROM sqlite_master WHERE type='table' AND name='cloud_diagnostics'").get()) {
            if (path !== ':memory:' && (db.prepare('SELECT 1 FROM diagnostics LIMIT 1').get() || db.prepare('SELECT 1 FROM sessions LIMIT 1').get() || db.prepare('SELECT 1 FROM projects LIMIT 1').get())) {
                const backup = path + '.before-cloud-diagnostics-' + Date.now() + '.sqlite';
                db.prepare('VACUUM INTO ?').run(backup); chmodSync(backup, 0o600);
            }
            db.exec("CREATE TABLE cloud_diagnostics(id TEXT PRIMARY KEY,fingerprint TEXT NOT NULL,endpoint TEXT NOT NULL,method TEXT NOT NULL,kind TEXT NOT NULL,message TEXT NOT NULL,httpStatus INTEGER,businessCode TEXT,responseBody TEXT,context TEXT NOT NULL,createdAt TEXT NOT NULL,lastSeenAt TEXT NOT NULL,occurrences INTEGER NOT NULL DEFAULT 1)");
        }
        const columns = db.prepare('PRAGMA table_info(cloud_diagnostics)').all() as { name: string }[];
        if (!columns.some(column => column.name === 'lastSeenAt')) {
            // The recent-diagnostics index identifies the existing last-seen clock.
            const recent = db.prepare('PRAGMA index_info(cloud_diagnostic_recent)').get();
            if (!recent || typeof recent.name !== 'string') throw new Error('缺少云诊断时间索引');
            db.exec(`ALTER TABLE cloud_diagnostics RENAME COLUMN "${recent.name.replaceAll('"', '""')}" TO lastSeenAt`);
        }
        if (path !== ':memory:' && !columns.some(column => column.name === 'url') && db.prepare('SELECT 1 FROM cloud_diagnostics LIMIT 1').get()) {
            const backup = `${path}.before-diagnostic-connections-${Date.now()}.sqlite`;
            db.prepare('VACUUM INTO ?').run(backup); chmodSync(backup, 0o600);
        }
        for (const column of ['url', 'reason']) {
            if (!columns.some(item => item.name === column))
                db.exec(`ALTER TABLE cloud_diagnostics ADD COLUMN ${column} TEXT`);
        }
        db.exec('CREATE INDEX IF NOT EXISTS cloud_diagnostic_recent ON cloud_diagnostics(lastSeenAt DESC); CREATE INDEX IF NOT EXISTS cloud_diagnostic_fingerprint ON cloud_diagnostics(fingerprint,lastSeenAt)');
    }
    record(input: CloudFailure) {
        const failure = { ...input, ...this.summary(input), responseBody: null };
        const fingerprint = createHash('sha256').update(JSON.stringify(failure)).digest('hex'), time = new Date().toISOString();
        const cutoff = new Date(Date.now() - 60000).toISOString();
        const previous = this.db.prepare('SELECT id FROM cloud_diagnostics WHERE fingerprint=? AND lastSeenAt>=? AND createdAt>? ORDER BY lastSeenAt DESC LIMIT 1').get(fingerprint, cutoff, new Date(Date.now() - retentionMs).toISOString());
        if (previous) {
            this.db.prepare('UPDATE cloud_diagnostics SET lastSeenAt=?,occurrences=occurrences+1 WHERE id=?').run(time, String(previous.id)); return;
        }
        this.db.prepare('INSERT INTO cloud_diagnostics(id,fingerprint,endpoint,method,kind,message,httpStatus,businessCode,responseBody,context,createdAt,lastSeenAt,url,reason) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)')
            .run(randomUUID(), fingerprint, failure.endpoint, failure.method, failure.kind, failure.message, failure.httpStatus,
                failure.businessCode === null ? null : JSON.stringify(failure.businessCode), failure.responseBody, JSON.stringify(failure.context), time, time, failure.url ?? null, failure.reason ?? null);
    }
    private summary(row: Pick<CloudFailure, 'kind' | 'endpoint' | 'httpStatus' | 'reason' | 'businessCode'>) {
        const businessCode = safeBusinessCode(row.businessCode);
        const message = 'MemOS ' + row.endpoint + ' ' + row.kind + (row.httpStatus ? ' HTTP ' + row.httpStatus : '')
            + (businessCode !== null ? ' (code ' + businessCode + ')' : '');
        return { businessCode, message, reason: row.reason === 'insufficient_quota' ? row.reason : undefined };
    }
    private parse(row: Record<string, unknown>) {
        const { fingerprint: _fingerprint, ...value } = row;
        // Older databases may contain echoed conversation text, including in the message and reason.
        const diagnostic = { ...value, businessCode: row.businessCode === null ? null : JSON.parse(String(row.businessCode)),
            context: JSON.parse(String(row.context)) } as unknown as CloudDiagnostic;
        return { ...diagnostic, ...this.summary(diagnostic) };
    }
    list({ endpoint = '', page = 1, size = 50 }: { endpoint?: string; page?: number; size?: number } = {}) {
        if (endpoint && !endpoints.includes(endpoint)) throw new Error('未知云服务操作');
        page = Number.isFinite(page) ? Math.max(1, Math.floor(page)) : 1;
        size = Number.isFinite(size) ? Math.min(100, Math.max(1, Math.floor(size))) : 50;
        const where = endpoint ? ' WHERE endpoint=?' : '', args = endpoint ? [endpoint] : [];
        const total = Number(this.db.prepare('SELECT count(*) n FROM cloud_diagnostics' + where).get(...args)!.n);
        const rows = this.db.prepare('SELECT id,endpoint,method,kind,message,httpStatus,businessCode,context,createdAt,lastSeenAt,occurrences,url,reason FROM cloud_diagnostics' + where + ' ORDER BY lastSeenAt DESC,rowid DESC LIMIT ? OFFSET ?').all(...args, size, (page - 1) * size);
        return { items: rows.map(row => this.parse(row)) as Omit<CloudDiagnostic, 'responseBody'>[], total, page, size };
    }
    detail(id: string): CloudDiagnostic | undefined {
        const row = this.db.prepare('SELECT id,fingerprint,endpoint,method,kind,message,httpStatus,businessCode,NULL AS responseBody,context,createdAt,lastSeenAt,occurrences,url,reason FROM cloud_diagnostics WHERE id=?').get(id);
        return row ? this.parse(row) : undefined;
    }
    export() {
        return this.db.prepare('SELECT id,fingerprint,endpoint,method,kind,message,httpStatus,businessCode,NULL AS responseBody,context,createdAt,lastSeenAt,occurrences,url,reason FROM cloud_diagnostics ORDER BY lastSeenAt DESC,rowid DESC').all().map(row => this.parse(row));
    }
}
