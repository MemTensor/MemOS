import { AsyncLocalStorage } from 'node:async_hooks';
import { createHash, randomUUID } from 'node:crypto';
import { adapterConfigured } from './installation.ts';
import { compactCapture } from './capture-transport.ts';
import type { AgentEvent } from '../types.ts';
import { execFile } from 'node:child_process';
import { promisify } from 'node:util';
import { fileURLToPath } from 'node:url';
import { defaultDataDir } from '../../config/config.ts';
import { packageModule } from '../../runtime/paths.ts';
import { LOCAL_API_VERSION } from '../../runtime/revision.ts';
import { running, managedAlive, startupActive, pause, requireCompatible } from '../../runtime/service-state.ts';
import { currentBudget, budgetSignal, throwIfExpired, withDeadline, withSearchIdentity, type RequestBudget } from './deadline.ts';
import { maxBodyBytes, PayloadTooLarge } from './payload-limit.ts';
export { maxBodyBytes, PayloadTooLarge };
const execute = promisify(execFile);
// Carry the host across tool-specific callbacks as well as normal event delivery.
const hookAgent = new AsyncLocalStorage<string>();
export async function withHookAgent<T>(agent: string, work: () => Promise<T>): Promise<T | undefined> {
    // Cached commands may outlive their installation. Explicit URLs cannot start a local runtime.
    if (process.env.MEMOS_PM_URL || hookAgent.getStore() === agent) return work();
    if (!adapterConfigured(agent)) return;
    return hookAgent.run(agent, work);
}

const starting = new Map<string, Promise<string>>();
let failure: { key: string; until: number; error: unknown } | undefined;
/** Only a failed service probe is safe to retry before a request was sent. */
export function serviceRetryDelay(error: unknown): number | undefined {
    if (failure && failure.error === error) return Math.max(0, failure.until - Date.now());
}
async function startService(agent?: string, searchDeadline?: number, signal?: AbortSignal): Promise<string> {
    // A detached Promise still leaves the health-check socket keeping a short-lived Hook alive.
    const probe = async (timeout: number) => {
        const result = await running(budgetSignal(timeout, { deadlineAt: searchDeadline, signal }));
        signal?.throwIfAborted();
        throwIfExpired(searchDeadline);
        return result;
    };
    if (process.env.MEMOS_PM_URL) {
        const external = await probe(5000);
        if (!external) throw new Error('The specified local service is unavailable');
        return requireCompatible(external);
    }
    // A manager may be draining/replacing the service. Its lock is owned across processes.
    for (let attempt = 0; startupActive() && attempt < 300; attempt++) {
        throwIfExpired(searchDeadline);
        await pause(searchDeadline === undefined ? 100 : Math.min(100, searchDeadline - Date.now()), undefined, { signal });
    }
    if (startupActive()) throw new Error('The local service is upgrading; retry shortly');
    const existing = await probe(2000) ?? (managedAlive() ? await probe(5000) : null);
    if (existing) return requireCompatible(existing);
    if (managedAlive()) throw new Error('The local service is busy or unresponsive; its process was not replaced');
    // Read the current on-disk launcher in a fresh process, even inside a resident old host.
    const args = [fileURLToPath(packageModule('runtime/manage')), 'ensure'];
    if (agent) args.push(agent);
    const result = await execute(process.execPath, args, { env: process.env, timeout: 60000, maxBuffer: 1024 * 1024 });
    const value = JSON.parse(result.stdout.trim()) as { url: string };
    const ready = await probe(5000);
    if (!ready || ready.url !== value.url) throw new Error('The local service did not become ready');
    return requireCompatible(ready);
}
export async function ensureService(): Promise<string> {
    const agent = hookAgent.getStore();
    // A shorter probe must never interrupt another client sharing the service.
    const budget = currentBudget();
    if (budget.searchIdentity) return startService(agent, budget.deadlineAt, budget.signal);
    const key = JSON.stringify([defaultDataDir(), process.env.MEMOS_PM_URL, agent]);
    if (failure?.key === key && failure.until > Date.now()) throw failure.error;
    const pending = starting.get(key);
    if (pending) return pending;
    const request = startService(agent).catch(error => {
        failure = { key, until: Date.now() + 2000, error }; throw error;
    }).finally(() => { starting.delete(key); });
    starting.set(key, request);
    return request;
}
/** Only fixed local failure codes may cross the Hook/CLI boundary. */
export function searchIOFailure(error: unknown) {
    const code = (error as {code?: unknown} | undefined)?.code;
    if (code !== 'IO_BUSY' && code !== 'IO_STALLED') return;
    return {ok: false, status: 'UNAVAILABLE', data: null,
        error: {code, message: code + ' — Local file access is unavailable. Retry shortly.'}} as const;
}

export async function serviceRequest<T = any>(path: string, body?: unknown, method?: string, headers: Record<string, string> = {}, budget: RequestBudget = currentBudget()): Promise<T> {
    // Discovery still consumes identity time. The final response may include a slow cloud search.
    const identity = (path === '/api/search' || path === '/api/mcp') && headers['x-memos-deadline-at'];
    budget.signal?.throwIfAborted();
    // Never start or wait for an upgrade to retire an already failed search.
    let url: string;
    if (path === '/api/codex-shell-call/end' && budget.deadlineAt !== undefined && budget.searchIdentity) {
        const existing = await running(Math.max(1, budget.deadlineAt - Date.now()));
        if (!existing) throw new Error('The local service is unavailable');
        url = requireCompatible(existing);
    } else {
        url = identity ? await withSearchIdentity(Number(identity), ensureService)
            : await withDeadline(budget.deadlineAt, ensureService);
    }
    budget.signal?.throwIfAborted();
    throwIfExpired(budget.deadlineAt);
    const send = async (data: string | Uint8Array<ArrayBuffer> | undefined, extra: Record<string,string> = {}, expectedOffset?: number) => {
        // Give each frame its own network timeout, never extending the host deadline.
        const signal = path === '/api/add' && budget.deadlineAt === undefined ? undefined : budgetSignal(path === '/api/admin' ? 60000 : 20000, budget);
        const response = await fetch(url + path, { method: method ?? (body === undefined ? 'GET' : 'POST'),
            headers: { ...(budget.deadlineAt !== undefined ? { 'x-memos-deadline-at': String(budget.deadlineAt) } : {}),
                ...headers, 'Content-Type': 'application/json', 'x-memos-api-version': String(LOCAL_API_VERSION), ...extra },
            body: data, signal });
        const result = await response.json() as T & { error?: unknown; code?: string };
        if (response.status === 413 && result.code !== 'CAPTURE_TOO_LARGE') throw new PayloadTooLarge();
        if (!response.ok) throw Object.assign(new Error(typeof result.error === 'string' ? result.error : 'Local service request failed'),
            { code: result.code ?? 'SERVICE_UNAVAILABLE' });
        if (extra['x-memos-transfer'] && (expectedOffset === undefined ? response.status !== 200
            : response.status !== 202 || (result as { offset?: number }).offset !== expectedOffset))
            throw new Error('Unexpected capture acknowledgement');
        return result;
    };
    const json = body === undefined ? undefined : JSON.stringify(path === '/api/events' ? compactCapture(body as AgentEvent) : body);
    if (path !== '/api/events' || !json || Buffer.byteLength(json) <= maxBodyBytes) return send(json);
    // Commit one event only after every ordered byte range and the complete checksum agree.
    const bytes = Buffer.from(json), id = randomUUID();
    const digest = createHash('sha256').update(bytes).digest('hex');
    for (let start = 0; ; start += maxBodyBytes) {
        const end = Math.min(start + maxBodyBytes, bytes.length);
        const result = await send(bytes.subarray(start, end), { 'Content-Type': 'application/octet-stream',
            'x-memos-transfer': id, 'x-memos-sha256': digest, 'Content-Range': 'bytes ' + start + '-' + (end - 1) + '/' + bytes.length },
            end < bytes.length ? end : undefined);
        if (end === bytes.length) return result;
    }
}

/** Local capture eligibility only. Cloud retrieval and upload check their own authorization. */
export async function isMemoryActive(agentType: string, cwd: string, nativeSessionId?: string, parentNativeSessionId?: string): Promise<boolean> {
 const query = new URLSearchParams({ agentType, cwd });
 if (nativeSessionId) query.set('nativeSessionId', nativeSessionId);
 if (parentNativeSessionId) query.set('parentNativeSessionId', parentNativeSessionId);
 return (await serviceRequest<{ active: boolean }>(`/api/activation?${query}`)).active === true;
}
