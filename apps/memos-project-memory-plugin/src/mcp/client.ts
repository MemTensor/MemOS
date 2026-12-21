import { spawn, type ChildProcessWithoutNullStreams } from 'node:child_process';
import { createInterface } from 'node:readline';
import { object } from '../adapters/_shared/transcript.ts';

interface Options { command: string; args: string[]; env?: NodeJS.ProcessEnv }
interface Pending { resolve(value: unknown): void; reject(error: Error): void; cleanup(): void }

/** Standard stdio MCP transport shared by adapters that can supply exact execution metadata. */
export class StdioMcpClient {
    private child?: ChildProcessWithoutNullStreams;
    private ready?: Promise<void>;
    private pending = new Map<number, Pending>();
    private nextId = 0;
    private closed = false;
    private options: Options;

    constructor(options: Options) { this.options = options; }

    private lost(child: ChildProcessWithoutNullStreams, error: Error) {
        if (this.child !== child) return;
        this.child = undefined;
        this.ready = undefined;
        for (const request of this.pending.values()) { request.cleanup(); request.reject(error); }
        this.pending.clear();
        child.kill('SIGTERM');
    }

    private connect(): Promise<void> {
        if (this.closed) return Promise.reject(new Error('MCP client is closed'));
        if (this.ready) return this.ready;
        const child = spawn(this.options.command, this.options.args, { env: this.options.env, stdio: 'pipe' });
        this.child = child;
        // Protocol stdout belongs to JSON-RPC. Never copy child diagnostics or identity into model results.
        child.stderr.resume();
        const lines = createInterface({ input: child.stdout });
        lines.on('line', line => {
            if (this.child !== child) return;
            let reply: Record<string, any>;
            try { reply = object(JSON.parse(line)); }
            catch { this.lost(child, new Error('Invalid MCP response')); child.kill(); return; }
            if (reply.jsonrpc === '2.0' && typeof reply.method === 'string') {
                if (typeof reply.id === 'number' || typeof reply.id === 'string')
                    child.stdin.write(JSON.stringify({ jsonrpc: '2.0', id: reply.id, ...(reply.method === 'ping' ? { result: {} } : { error: { code: -32601, message: 'Method not found' } }) }) + '\n');
                return;
            }
            if (reply.jsonrpc !== '2.0' || typeof reply.id !== 'number') return;
            const request = this.pending.get(reply.id);
            if (!request) return;
            this.pending.delete(reply.id); request.cleanup();
            if (reply.error) request.reject(new Error('MCP protocol request failed'));
            else if (Object.hasOwn(reply, 'result')) request.resolve(reply.result);
            else request.reject(new Error('Invalid MCP response'));
        });
        child.on('error', () => this.lost(child, new Error('MCP process could not start')));
        child.stdin.on('error', () => this.lost(child, new Error('MCP input stream closed')));
        child.on('close', () => { lines.close(); this.lost(child, new Error('MCP connection closed; check write receipts before retrying')); });
        const ready = this.request('initialize', { protocolVersion: '2025-11-25', capabilities: {}, clientInfo: { name: 'memos-host-context', version: '0.1.0' } })
            .then(value => {
                const result = object(value);
                if (this.child !== child || result.protocolVersion !== '2025-11-25' || !object(result.capabilities).tools)
                    throw new Error('MCP initialization failed');
                child.stdin.write(JSON.stringify({ jsonrpc: '2.0', method: 'notifications/initialized' }) + '\n');
            });
        this.ready = ready;
        ready.catch(() => { this.lost(child, new Error('MCP initialization failed')); child.kill(); });
        return ready;
    }

    private request(method: string, params: unknown, signal?: AbortSignal): Promise<unknown> {
        if (signal?.aborted) return Promise.reject(new Error('MCP request cancelled'));
        const child = this.child;
        if (!child || child.stdin.destroyed) return Promise.reject(new Error('MCP connection is unavailable'));
        const id = ++this.nextId;
        return new Promise((resolve, reject) => {
            const cancel = (message: string) => {
                const request = this.pending.get(id);
                if (!request) return;
                this.pending.delete(id); request.cleanup(); reject(new Error(message));
                if (this.child === child && !child.stdin.destroyed)
                    child.stdin.write(JSON.stringify({ jsonrpc: '2.0', method: 'notifications/cancelled', params: { requestId: id } }) + '\n');
            };
            const abort = () => cancel('MCP request cancelled; check write receipts before retrying');
            const timer = setTimeout(() => cancel('MCP request timed out; check write receipts before retrying'), 20000);
            timer.unref();
            const cleanup = () => { clearTimeout(timer); signal?.removeEventListener('abort', abort); };
            this.pending.set(id, { resolve, reject, cleanup });
            signal?.addEventListener('abort', abort, { once: true });
            child.stdin.write(JSON.stringify({ jsonrpc: '2.0', id, method, params }) + '\n');
        });
    }

    async listTools(): Promise<Array<Record<string, any>>> {
        await this.connect();
        const result = object(await this.request('tools/list', {}));
        if (!Array.isArray(result.tools) || result.tools.some(tool => typeof object(tool).name !== 'string' || object(object(tool).inputSchema).type !== 'object'))
            throw new Error('Invalid MCP tool list');
        return result.tools;
    }

    async callTool(name: string, args: unknown, metadata: Record<string, unknown>, signal?: AbortSignal): Promise<Record<string, any>> {
        // Freeze the caller-owned identity before any connection await. Never re-resolve a later turn.
        const params = JSON.parse(JSON.stringify({ name, arguments: args, _meta: metadata }));
        await this.connect();
        const result = object(await this.request('tools/call', params, signal));
        if (!Array.isArray(result.content)) throw new Error('Invalid MCP tool result');
        return result;
    }

    async close(): Promise<void> {
        this.closed = true;
        const child = this.child;
        if (!child) return;
        this.lost(child, new Error('MCP client is closed'));
        await new Promise<void>(resolve => {
            const timer = setTimeout(() => child.kill('SIGKILL'), 2000);
            timer.unref();
            child.once('close', () => { clearTimeout(timer); resolve(); });
            child.kill('SIGTERM');
        });
    }
}
