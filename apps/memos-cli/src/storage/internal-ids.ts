import { createHash } from 'node:crypto';
import { chmodSync, existsSync } from 'node:fs';
import type { DatabaseSync } from 'node:sqlite';

type Kind = 'source' | 'turn' | 'connection';
const prefixes: Record<Kind, string> = { source: 'src1_', turn: 'turn1_', connection: 'conn1_' };

const idSchema = `(kind TEXT NOT NULL, key TEXT NOT NULL, originalValue TEXT NOT NULL,
    PRIMARY KEY(kind,key))`;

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
        if (writable) db.exec(`CREATE TABLE IF NOT EXISTS internal_id_values${idSchema}`);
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
    private removeOriginalIndex() {
        const db = this.db;
        if (!db.prepare(`SELECT 1 FROM pragma_index_list('internal_id_values') i WHERE i.origin='u'
            AND (SELECT group_concat(name, ',' ORDER BY seqno) FROM pragma_index_info(i.name))='kind,originalValue'`).get()) return;
        // The key is deterministic. Keep rowids stable for the metadata pruning cursor.
        if (db.isTransaction) return;
        try {
            db.exec(`BEGIN IMMEDIATE;
                CREATE TABLE internal_id_values_new${idSchema};
                INSERT INTO internal_id_values_new(rowid,kind,key,originalValue)
                    SELECT rowid,kind,key,originalValue FROM internal_id_values;
                DROP TABLE internal_id_values;
                ALTER TABLE internal_id_values_new RENAME TO internal_id_values;
                COMMIT`);
        } catch (error) {
            if (db.isTransaction) db.exec('ROLLBACK');
            // The old schema remains usable. Retry this optional optimization on next startup.
            process.stderr.write(`Internal ID index migration deferred: ${String(error)}\n`);
        }
    }
    migrate(path: string) {
        this.removeOriginalIndex();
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
