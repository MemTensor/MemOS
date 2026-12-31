import fs from 'node:fs';
import { dirname } from 'node:path';
import type { DatabaseSync } from 'node:sqlite';

export const trimTarget = 1024 ** 3;
export const trimThreshold = 2 * trimTarget;

export function captureCapacity(db: DatabaseSync) {
    const path = db.location();
    const bytes = path === null ? 0 : fs.statSync(path).size + (fs.statSync(path + '-wal', { throwIfNoEntry: false })?.size ?? 0);
    const volume = path === null ? undefined : fs.statfsSync(dirname(path));
    const availableBytes = volume ? volume.bavail * volume.bsize : null;
    // Leave disk space for in-flight transactions, delivery receipts and WAL checkpoints.
    // WAL frames can replace existing pages. Count logical pages once and exclude reusable pages.
    const usedBytes = bytes < trimTarget ? bytes : Number(db.prepare(
        'SELECT (page_count-freelist_count)*page_size AS used FROM pragma_page_count,pragma_freelist_count,pragma_page_size'
    ).get()!.used);
    const stopped = usedBytes >= 5 * 1024 ** 3 || availableBytes !== null && availableBytes <= 512 * 1024 ** 2;
    return { status: stopped ? 'stopped' : 'ok', bytes, usedBytes, availableBytes } as const;
}

export class CaptureCapacityError extends Error {
    constructor() { super('Capture is paused: the database reached 5 GiB or free disk space is insufficient. Check local storage.'); }
}
