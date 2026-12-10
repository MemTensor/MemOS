import fs from 'node:fs';
import { dirname } from 'node:path';

export function captureCapacity(path: string | null) {
    const bytes = path === null ? 0 : fs.statSync(path).size + (fs.statSync(path + '-wal', { throwIfNoEntry: false })?.size ?? 0);
    const volume = path === null ? undefined : fs.statfsSync(dirname(path));
    const availableBytes = volume ? volume.bavail * volume.bsize : null;
    // Leave disk space for in-flight transactions, delivery receipts and WAL checkpoints.
    const stopped = bytes >= 5 * 1024 ** 3 || availableBytes !== null && availableBytes <= 512 * 1024 ** 2;
    const status = stopped ? 'stopped' : bytes >= 2 * 1024 ** 3 ? 'warning' : 'ok';
    return { status, bytes, availableBytes } as const;
}

export class CaptureCapacityError extends Error {
    constructor() { super('Capture is paused: the database and WAL reached 5 GiB or free disk space is insufficient. Check local storage.'); }
}
