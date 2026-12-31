import { budgetSignal, searchIdentityMs, type RequestBudget } from '../adapters/_shared/deadline.ts';
import { FileBusy } from './file-io.ts';

/** Charge only local Codex verification. Approval and the cloud request have their own lifetimes. */
export class SearchIdentity {
    readonly disconnected?: AbortSignal;
    deadlineAt: number;
    signal: AbortSignal;
    private remaining = 0;

    constructor(budget: RequestBudget = {}, limit = searchIdentityMs) {
        this.disconnected = budget.signal;
        this.deadlineAt = Math.min(Date.now() + limit, budget.deadlineAt ?? Infinity);
        this.check();
        this.signal = budgetSignal(limit, budget);
    }

    check() {
        if (this.disconnected?.aborted || Date.now() >= this.deadlineAt) throw new FileBusy();
    }

    // Wrap shared work without cancelling the underlying capture or binding refresh.
    async wait<T>(start: () => Promise<T>, stalled?: AbortSignal): Promise<T> {
        this.check();
        const signal = stalled ? AbortSignal.any([this.signal, stalled]) : this.signal;
        if (signal.aborted) throw new FileBusy(stalled?.aborted);
        let cancel: () => void;
        const aborted = new Promise<never>((_, reject) => {
            cancel = () => reject(new FileBusy(stalled?.aborted));
            signal.addEventListener('abort', cancel, { once: true });
        });
        try {
            const value = await Promise.race([start(), aborted]);
            this.check();
            return value;
        } finally {
            signal.removeEventListener('abort', cancel!);
        }
    }

    pause() {
        this.check();
        this.remaining = this.deadlineAt - Date.now();
    }

    async recheck<T>(work: () => Promise<T>): Promise<T> {
        this.deadlineAt = Date.now() + this.remaining;
        this.signal = budgetSignal(this.remaining, { signal: this.disconnected });
        try { return await this.wait(work); }
        finally { this.remaining = this.deadlineAt - Date.now(); }
    }
}
