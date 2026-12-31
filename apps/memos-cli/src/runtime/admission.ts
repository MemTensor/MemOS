/** FIFO admission. A cancellation can remove a queued request, never a running one. */
export class Admission {
    readonly limit: number;
    constructor(limit: number) { this.limit = limit; }
    private active = 0;
    private readonly waiting = new Set<() => void>();

    get inUse() { return this.active; }
    get queued() { return this.waiting.size; }
    get backlogged() { return this.waiting.size > 0; }

    async run<T>(signal: AbortSignal, attempt: (queued: boolean) => Promise<T>): Promise<T> {
        signal.throwIfAborted();
        const queued = this.active >= this.limit;
        if (queued) {
            if (this.queued >= 4 * this.limit)
                throw Object.assign(new Error('Request queue is full'), { uncertain: false });
            await new Promise<void>((resolve, reject) => {
                const start = () => {
                    signal.removeEventListener('abort', cancel);
                    resolve();
                };
                const cancel = () => {
                    this.waiting.delete(start);
                    reject(signal.reason);
                };
                this.waiting.add(start);
                signal.addEventListener('abort', cancel, { once: true });
            });
        } else this.active++;
        try {
            signal.throwIfAborted();
            return await attempt(queued);
        } finally {
            // Hand the slot directly to the oldest waiter, even when this attempt failed.
            const next = this.waiting.values().next().value;
            if (next) { this.waiting.delete(next); next(); }
            else this.active--;
        }
    }
}
