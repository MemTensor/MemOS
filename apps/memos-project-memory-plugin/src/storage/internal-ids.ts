import { createHash } from 'node:crypto';
import { chmodSync, existsSync } from 'node:fs';
import type { DatabaseSync } from 'node:sqlite';

type Kind = 'source' | 'turn' | 'connection';
const prefixes: Record<Kind, string> = { source: 'src1_', turn: 'turn1_', connection: 'conn1_' };

/** Hash the complete identity. Keep the Codex trace namespace used by source routing. */
export function internalId(kind: Kind, value: string): string {
    if (Buffer.byteLength(value, 'utf8') <= 60) return value;
    const prefix = kind === 'source' && value.startsWith('codex:v2:') ? 'codex:v2:' : prefixes[kind];
    return prefix + createHash('sha256').update(value).digest('base64url');
}

/** Indexed IDs are compact; native values remain available for adapter replay and reconciliation. */
export class InternalIds {
    private db: DatabaseSync;
    private hasAliases: boolean;
    constructor(db: DatabaseSync, writable: boolean) {
        this.db = db;
        if (writable) db.exec(`CREATE TABLE IF NOT EXISTS internal_id_values(
            kind TEXT NOT NULL, key TEXT NOT NULL, originalValue TEXT NOT NULL,
            PRIMARY KEY(kind,key), UNIQUE(kind,originalValue))`);
        this.hasAliases = !!db.prepare("SELECT 1 FROM sqlite_master WHERE name='internal_id_values'").get();
        db.function('source_key', { deterministic: true }, value => value == null ? null : internalId('source', String(value)));
        db.function('turn_key', { deterministic: true }, value => value == null ? null : internalId('turn', String(value)));
    }
    remember(kind: Kind, value: string): string {
        const key = internalId(kind, value);
        if (key !== value) this.db.prepare('INSERT OR IGNORE INTO internal_id_values VALUES(?,?,?)').run(kind, key, value);
        return key;
    }
    original(kind: Kind, value: string): string {
        if (!this.hasAliases) return value;
        if (!value.startsWith(prefixes[kind]) && !(kind === 'source' && value.startsWith('codex:v2:'))) return value;
        return String(this.db.prepare('SELECT originalValue FROM internal_id_values WHERE kind=? AND key=?').get(kind, value)?.originalValue ?? value);
    }
    nativeRow<T extends Record<string, unknown>>(row: T): T {
        const result = { ...row };
        for (const [field, kind] of [['sourceId', 'source'], ['canonicalSourceId', 'source'], ['nativeKey', 'turn']] as const) {
            if (typeof result[field] === 'string') Object.assign(result, { [field]: this.original(kind, result[field] as string) });
        }
        return result;
    }
    migrate(path: string) {
        const targets: Array<[string, string, Kind]> = [
            ['traces', 'sourceId', 'source'], ['codex_event_meta', 'sourceId', 'source'],
            ['codex_event_sources', 'sourceId', 'source'], ['turns', 'nativeKey', 'turn'],
            ...['bindings', 'batches', 'space_domains', 'create_space_boundaries', 'project_overviews', 'batch_deliveries']
                .map(table => [table, 'connectionId', 'connection'] as [string, string, Kind]),
        ];
        const changes = targets.filter(([table, column]) => this.db.prepare(`PRAGMA table_info(${table})`).all()
            .some(field => field.name === column)).flatMap(([table, column, kind]) =>
                this.db.prepare(`SELECT rowid AS row,${column} AS value FROM ${table} WHERE length(CAST(${column} AS BLOB))>60`).all()
                    .map(row => ({ table, column, kind, row: Number(row.row), value: String(row.value) })));
        if (!changes.length) return;
        if (path !== ':memory:') {
            const backup = path + '.before-internal-ids-v1.sqlite';
            if (!existsSync(backup)) { this.db.prepare('VACUUM INTO ?').run(backup); chmodSync(backup, 0o600); }
        }
        this.db.exec('BEGIN IMMEDIATE');
        try {
            for (const change of changes) {
                const key = this.remember(change.kind, change.value);
                this.db.prepare(`UPDATE ${change.table} SET ${change.column}=? WHERE rowid=?`).run(key, change.row);
            }
            this.db.exec('COMMIT');
        } catch (error) { this.db.exec('ROLLBACK'); throw error; }
    }
}
