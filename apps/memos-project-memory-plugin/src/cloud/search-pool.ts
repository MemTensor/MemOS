import * as http from 'node:http';
import * as https from 'node:https';
import { text } from 'node:stream/consumers';

// Each queue owns its HTTP/1.1 sockets. Admission happens before the final access check.
export class PostPool {
    readonly limit: number;
    private readonly plain: http.Agent;
    private readonly secure: https.Agent;

    constructor(limit: number) {
        this.limit = limit;
        const options: http.AgentOptions = {
            keepAlive: true, maxSockets: limit, maxFreeSockets: Math.min(limit, 16), timeout: 15_000,
            // Respect Node's proxy opt-in without enabling environment proxies by default.
            proxyEnv: Reflect.get(http.globalAgent, 'options')?.proxyEnv,
        };
        this.plain = new http.Agent(options);
        this.secure = new https.Agent({ ...options, ALPNProtocols: ['http/1.1'] });
    }

    // Explicit HTTP/1.1 avoids serializing fetch's streaming POST bodies on a warm HTTP/2 connection.
    post(url: string | URL, headers: Record<string, string>, body: string | undefined, signal: AbortSignal):
        Promise<Pick<Response, 'status' | 'ok' | 'headers' | 'text'>> {
        const target = new URL(url);
        const secure = target.protocol === 'https:';
        const transport = secure ? https : http;
        const agent = secure ? this.secure : this.plain;
        return new Promise((resolve, reject) => {
            const req = transport.request(target, { agent, method: 'POST', signal,
                headers: { ...headers, 'Accept-Encoding': 'identity' } }, res => {
                const status = res.statusCode!;
                const responseHeaders = new Headers();
                if (res.headers['retry-after']) responseHeaders.set('Retry-After', res.headers['retry-after']);
                resolve({ status, ok: status >= 200 && status < 300, headers: responseHeaders, text: () => text(res) });
            });
            req.on('error', reject);
            req.end(body);
        });
    }

    close() {
        this.plain.destroy();
        this.secure.destroy();
    }

    private active = 0;
    private readonly waiting = new Set<() => void>();

    get backlogged() { return this.waiting.size > 0; }

    async run<T>(signal: AbortSignal, attempt: (queued: boolean) => Promise<T>): Promise<T> {
        signal.throwIfAborted();
        const queued = this.active >= this.limit;
        if (queued) {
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

// Project and personal callers share the same admission limits within a service.
export class MemoryPools {
    readonly searches = new PostPool(20);
    readonly writes = new PostPool(2);

    close() { this.searches.close(); this.writes.close(); }
}
