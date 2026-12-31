import type { LookupFunction } from 'node:net';
import { Admission } from '../runtime/admission.ts';
import * as http from 'node:http';
import * as https from 'node:https';
import { text } from 'node:stream/consumers';

// Each queue owns its HTTP/1.1 sockets. Admission happens before the final access check.
export class PostPool extends Admission {
    private readonly plain: http.Agent;
    private readonly secure: https.Agent;

    constructor(limit: number) {
        super(limit);
        const options: http.AgentOptions = {
            keepAlive: true, maxSockets: limit, maxFreeSockets: Math.min(limit, 16), timeout: 15_000,
            // Respect Node's proxy opt-in without enabling environment proxies by default.
            proxyEnv: Reflect.get(http.globalAgent, 'options')?.proxyEnv,
        };
        this.plain = new http.Agent(options);
        this.secure = new https.Agent({ ...options, ALPNProtocols: ['http/1.1'] });
    }

    // Explicit HTTP/1.1 avoids serializing fetch's streaming POST bodies on a warm HTTP/2 connection.
    post(url: string | URL, headers: Record<string, string>, body: string | undefined, signal: AbortSignal, lookup?: LookupFunction):
        Promise<Pick<Response, 'status' | 'ok' | 'headers' | 'text'>> {
        const target = new URL(url);
        const secure = target.protocol === 'https:';
        const transport = secure ? https : http;
        const agent = secure ? this.secure : this.plain;
        return new Promise((resolve, reject) => {
            const req = transport.request(target, { agent, method: 'POST', signal, lookup,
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
}

// Project and personal callers share the same admission limits within a service.
export class MemoryPools {
    readonly searches = new PostPool(20);
    readonly writes = new PostPool(2);

    close() { this.searches.close(); this.writes.close(); }
}
