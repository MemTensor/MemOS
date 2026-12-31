import { internalId } from './internal-ids.ts';
import { chmodSync, existsSync } from 'node:fs';
import type { Configuration } from '../config/config.ts';
import type { Store } from './store.ts';

/** Change only the proven same-account connection; URL or Key overrides never acquire legacy bindings. */
export function migrateUserId(store: Store, config: Configuration) {
    const previous = config.previousConnectionIdentity && internalId('connection', config.previousConnectionIdentity), next = config.migratedConnectionIdentity && internalId('connection', config.migratedConnectionIdentity);
    if (!previous || !next) return;
    const tables = ['bindings', 'batches', 'space_domains', 'create_space_boundaries', 'project_overviews', 'batch_deliveries', 'creation_upload_grants', 'local_turn_state', 'auto_space_attempts'];
    const existing = tables.filter(table => store.rows(`PRAGMA table_info(${table})`).some(column => column.name === 'connectionId'));
    const path = store.row('PRAGMA database_list')?.file;
    if (path && existing.some(table => store.row(`SELECT 1 FROM ${table} WHERE connectionId=? LIMIT 1`, previous))) {
        const backup = `${path}.before-memos-cli-user.sqlite`;
        if (!existsSync(backup)) { store.db.prepare('VACUUM INTO ?').run(backup); chmodSync(backup, 0o600); }
    }
    store.db.exec('BEGIN IMMEDIATE');
    try {
        for (const table of existing) store.db.prepare(`UPDATE ${table} SET connectionId=? WHERE connectionId=?`).run(next, previous);
        store.db.exec('COMMIT');
    } catch (error) { store.db.exec('ROLLBACK'); throw error; }
    config.completeIdentityMigration();
}
