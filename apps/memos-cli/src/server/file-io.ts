import { stat } from 'node:fs/promises';
import { monitorEventLoopDelay } from 'node:perf_hooks';
import { Admission } from '../runtime/admission.ts';
import { budgetSignal } from '../adapters/_shared/deadline.ts';

const slowReadMs = 2000;
export const stalledReadMs = 10_000;

/** Health reads only memory. A stuck probe must never enqueue a second probe. */
export class FileIO {
    private readonly probe: (directory: string) => Promise<unknown>;
    constructor(probe: (directory: string) => Promise<unknown> = stat) { this.probe = probe; }

    private readonly pool = new Admission(2);
    private readonly closed = new AbortController();
    private readonly active = new Set<{ operation: string; started: number }>();
    private readonly lag = monitorEventLoopDelay();
    private probing?: number;
    private sampled?: number;
    private next = 0;
    private failures = 0;
    private remaining = 0;
    private rejected = 0;
    private completed = 0;
    private lastLag = 0;
    coalesced = 0;
    private readonly recent: { operation: string; finished: number; waitMs: number; runMs: number; ok: boolean }[] = [];

    private record(operation: string, queued: number, started: number, ok: boolean) {
        const finished = performance.now();
        this.recent.push({ operation, finished, waitMs: Math.round(started - queued), runMs: Math.round(finished - started), ok });
        if (this.recent.length > 256) this.recent.shift();
    }

    start(directory: string) { this.lag.enable(); this.tick(directory); }
    close() { this.closed.abort(); this.lag.disable(); }

    tick(directory: string) {
        const now = performance.now();
        this.lastLag = Math.round(this.lag.max / 1e6);
        this.lag.reset();
        if (this.probing !== undefined || now < this.next || this.closed.signal.aborted) return;
        this.probing = now;
        const finish = (ok: boolean) => {
            const end = performance.now();
            this.record('probe', now, now, ok);
            this.sampled = end;
            this.probing = undefined;
            if (!ok) {
                this.remaining = 3;
                this.failures++;
                this.next = end + Math.min(60_000, 5000 * 2 ** (this.failures - 1));
            } else {
                this.failures = 0;
                if (end - now >= slowReadMs) this.remaining = 3;
                else if (this.remaining) this.remaining--;
                this.next = end + (this.remaining ? 2000 : 5000);
            }
        };
        void this.probe(directory).then(() => finish(true), () => finish(false));
    }

    get probeStalled() { return this.probing !== undefined && performance.now() - this.probing >= stalledReadMs; }

    get state() {
        const now = performance.now();
        // Even a healthy stat can bypass two blocked application reads. Both slots
        // have been stuck only as long as the younger of the two operations.
        const fullSince = this.active.size === this.pool.limit
            ? Math.max(...Array.from(this.active, task => task.started)) : now;
        const age = now - Math.min(this.probing ?? now, fullSince);
        if (age >= stalledReadMs) return 'stalled';
        if (this.failures || age >= slowReadMs) return 'degraded';
        if (this.remaining) return 'recovering';
        if (age >= 500 || this.pool.backlogged) return 'busy';
        return this.sampled === undefined ? 'unknown' : 'ok';
    }

    get paused() {
        const state = this.state;
        return state === 'degraded' || state === 'stalled' || state === 'recovering';
    }

    get captureDelayed() {
        const cutoff = performance.now() - slowReadMs;
        for (const task of this.active)
            if (task.operation.startsWith('capture.') && task.started <= cutoff) return true;
        return false;
    }

    get canScan() {
        // Admission still owns a slot while handing it to the next reader.
        return !this.paused && !this.pool.backlogged && this.pool.inUse < (this.state === 'busy' ? 1 : this.pool.limit);
    }

    snapshot() {
        const now = performance.now(), fileIO = this.state;
        const ages = [...this.active].map(task => Math.round(now - task.started));
        return { fileIO, oldestPendingMs: Math.max(...ages, this.probing === undefined ? 0 : Math.round(now - this.probing)),
            sampleAgeMs: this.sampled === undefined ? null : Math.round(now - this.sampled),
            reason: this.paused ? (this.failures ? 'IO_PROBE_FAILED' : fileIO === 'recovering' ? 'IO_RECOVERING' : 'IO_NO_PROGRESS') : undefined };
    }

    diagnostics() {
        const now = performance.now();
        const recent = this.recent.filter(task => now - task.finished <= 600_000);
        const durations = recent.map(task => task.runMs).sort((a, b) => a - b);
        return { eventLoopDelayMs: this.lastLag, coalesced: this.coalesced,
            p95Ms: durations[Math.ceil(durations.length * .95) - 1] ?? null,
            recent: recent.map(({ finished, ...task }) => ({ ...task, agoMs: Math.round(now - finished) })),
            probesInFlight: Number(this.probing !== undefined), queued: this.pool.queued,
            completed: this.completed, rejected: this.rejected,
            active: [...this.active].map(({ operation, started }) => ({ operation, ageMs: Math.round(now - started) })) };
    }

    // Apply caller deadlines OUTSIDE run(). The slot belongs to the actual operation.
    async run<T>(operation: string, work: () => Promise<T>, mode: 'request' | 'poll' = 'request'): Promise<T> {
        const queued = performance.now();
        // A poll has one owner per source. Keep its FIFO position across ticks
        // instead of expiring the same slow queue tail on every pass.
        const signal = mode === 'poll' ? this.closed.signal : budgetSignal(250, {}, this.closed.signal);
        let admitted = false;
        try {
            if (this.paused) throw new Error('File I/O unavailable');
            return await this.pool.run(signal, async () => {
                if (this.paused || this.closed.signal.aborted) throw new Error('File I/O unavailable');
                admitted = true;
                const task = { operation, started: performance.now() };
                this.active.add(task);
                let ok = false;
                try {
                    const result = await work();
                    ok = true;
                    return result;
                } finally {
                    this.active.delete(task);
                    this.completed++;
                    this.record(operation, queued, task.started, ok);
                }
            });
        } catch (error) {
            if (admitted) throw error;
            this.rejected++;
            throw new FileBusy(this.paused);
        }
    }
}

export class FileBusy extends Error {
    readonly code: string;
    constructor(stalled = false) {
        super('Local file access is busy. Retry shortly or run memos doctor.');
        this.code = stalled ? 'IO_STALLED' : 'IO_BUSY';
    }
}
