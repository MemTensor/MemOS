import { parentPort, workerData } from 'node:worker_threads';
import { DatabaseSync } from 'node:sqlite';
import { Store } from '../storage/store.ts';

const { path, home } = workerData as { path: string; home?: string };
const store = new Store(new DatabaseSync(path, { readOnly: true }), undefined, home);

parentPort!.on('message', () => {
    try {
        // Keep the batched statistics on one WAL snapshot without blocking writers.
        store.db.exec('BEGIN');
        const sessions = store.orderedSessions();
        store.db.exec('COMMIT');
        parentPort!.postMessage({ sessions });
    } catch (error) {
        if (store.db.isTransaction) store.db.exec('ROLLBACK');
        parentPort!.postMessage({ error: error instanceof Error ? error.message : String(error) });
    }
});
