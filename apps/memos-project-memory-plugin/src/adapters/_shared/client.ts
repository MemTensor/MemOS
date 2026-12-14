import { execFile } from 'node:child_process';
import { promisify } from 'node:util';
import { fileURLToPath } from 'node:url';
import { defaultDataDir } from '../../config/config.ts';
import { packageModule } from '../../runtime/paths.ts';
import { LOCAL_API_VERSION } from '../../runtime/revision.ts';
import { running, managedAlive, startupActive, pause, requireCompatible } from '../../runtime/service-state.ts';
import { currentBudget, budgetSignal, throwIfExpired, withDeadline, type RequestBudget } from './deadline.ts';
export const maxBodyBytes = 2 * 1024 * 1024;
const execute = promisify(execFile);
let starting: Promise<string> | null = null;
let failure: { key: string; until: number; error: unknown } | undefined;
async function startService(): Promise<string> {
    if (process.env.MEMOS_PM_URL) {
        const external = await running(5000);
        if (!external) throw new Error('The specified local service is unavailable');
        return requireCompatible(external);
    }
    // A manager may be draining/replacing the service. Its lock is owned across processes.
    for (let attempt = 0; startupActive() && attempt < 300; attempt++) await pause(100);
    if (startupActive()) throw new Error('The local service is upgrading; retry shortly');
    const existing = await running() ?? (managedAlive() ? await running(5000) : null);
    if (existing) return requireCompatible(existing);
    if (managedAlive()) throw new Error('The local service is busy or unresponsive; its process was not replaced');
    // Read the current on-disk launcher in a fresh process, even inside a resident old host.
    const result = await execute(process.execPath, [fileURLToPath(packageModule('runtime/manage')), 'ensure'], { env: process.env, timeout: 60000, maxBuffer: 1024 * 1024 });
    const value = JSON.parse(result.stdout.trim()) as { url: string };
    const ready = await running(5000);
    if (!ready || ready.url !== value.url) throw new Error('The local service did not become ready');
    return requireCompatible(ready);
}
export async function ensureService(): Promise<string> {
    const key = defaultDataDir() + ':' + (process.env.MEMOS_PM_URL ?? '');
    if (failure?.key === key && failure.until > Date.now()) throw failure.error;
    if (!starting) starting = startService().catch(error => {
        failure = { key, until: Date.now() + 2000, error }; throw error;
    }).finally(() => { starting = null; });
    return starting;
}
export async function serviceRequest<T = any>(path: string, body?: unknown, method?: string, headers: Record<string, string> = {}, budget: RequestBudget = currentBudget()): Promise<T> {
    const url = await withDeadline(budget.deadlineAt, () => ensureService());
    throwIfExpired(budget.deadlineAt);
    // An explicit add waits for a separately time-limited cloud receipt from each bound Space.
    const response = await fetch(url + path, { method: method ?? (body === undefined ? 'GET' : 'POST'), headers: { ...headers, 'Content-Type': 'application/json', 'x-memos-api-version': String(LOCAL_API_VERSION),
        ...(budget.deadlineAt !== undefined ? { 'x-memos-deadline-at': String(budget.deadlineAt) } : {}) }, body: body === undefined ? undefined : JSON.stringify(body),
        signal: path === '/api/add' && budget.deadlineAt === undefined ? undefined : budgetSignal(path === '/api/admin' ? 60000 : 20000, budget) });
    const result = await response.json() as T & {
        error?: unknown;
    };
    if (!response.ok)
        throw new Error(typeof result.error === 'string' ? result.error : 'Local service request failed');
    return result;
}

/** Binding is scoped to this host and workspace; never reuse an activation cache. */
export async function isMemoryActive(agentType: string, cwd: string, nativeSessionId?: string, parentNativeSessionId?: string): Promise<boolean> {
 const query = new URLSearchParams({ agentType, cwd });
 if (nativeSessionId) query.set('nativeSessionId', nativeSessionId);
 if (parentNativeSessionId) query.set('parentNativeSessionId', parentNativeSessionId);
 return (await serviceRequest<{ active: boolean }>(`/api/activation?${query}`)).active === true;
}
