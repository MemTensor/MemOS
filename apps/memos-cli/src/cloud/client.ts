import type { LookupFunction } from 'node:net';
import { PostPool, MemoryPools } from './search-pool.ts';
import { setTimeout as delay } from 'node:timers/promises';
import { connectionError, type Configuration } from '../config/config.ts';
import { cloudHeaders, prepareRequest, responseData, validateResponse } from './protocol.ts';
import { budgetSignal, throwIfExpired, withDeadline, type RequestBudget } from '../adapters/_shared/deadline.ts';

// A token error can arrive after the cloud has already stored the submitted messages.
export function uploadLimitError(code: unknown): string | undefined {
    if (String(code) === '40309') return 'UPLOAD_RATE_LIMITED (40309) Input token rate exceeded. Verify acceptance before resending.';
    if (code === 40305 || code === '40305') return 'UPLOAD_TOO_LARGE (40305) Input token limit exceeded. Messages may already be stored. Verify before resending.';
}

export interface CloudContext {
    sessionId?: string | null;
    conversationId?: string | null;
    agentType?: string;
    projectId?: string | null;
    projectName?: string;
    scopeId?: string;
    batchId?: string;
    spaceId?: string;
    taskId?: string;
}
export interface CloudFailure {
    endpoint: string;
    method: 'GET' | 'POST';
    url?: string;
    reason?: string;
    kind: 'http' | 'business' | 'timeout' | 'network' | 'response' | 'processing';
    message: string;
    httpStatus: number | null;
    businessCode: string | number | null;
    responseBody: string | null;
    context: CloudContext;
}
// Classify untrusted response text locally. Never copy it into errors or diagnostics.
export function quotaFailure(...values: unknown[]): boolean {
    return values.some(value => typeof value === 'string' && /insufficient[_ ]quota|quota[_ ](exceeded|exhausted)|insufficient balance|额度(不足|已用完|耗尽)|余额不足/i.test(value));
}

export function safeBusinessCode(value: unknown): string | number | null {
    return (typeof value === 'number' || typeof value === 'string') && /^-?[0-9]{1,12}$/.test(String(value)) ? value : null;
}

export function redactCloudText(text: string, apiKey: string): string {
    const key = apiKey.trim().replace(/^(?:Token|Bearer)\s+/i, '');
    // A rejected upload may echo all or part of a data URI in its error description.
    const redacted = text.replace(/data:[\w.+-]+\/[\w.+-]+;base64,[A-Za-z0-9+/=]+/gi, '[attachment]');
    const safe = key ? redacted.replaceAll(key, '[REDACTED]') : redacted;
    try {
        let changed = false;
        const value = JSON.parse(safe, (key, value) => {
            if (/^(authorization|api[_-]?key|access[_-]?token|refresh[_-]?token|password|secret|token)$/i.test(key)) { changed = true; return '[REDACTED]'; }
            return value;
        });
        return changed ? JSON.stringify(value, null, 2) : safe;
    } catch {
        return safe.replace(/((?:Authorization|api[_-]?key|access[_-]?token|refresh[_-]?token|password|secret|token)["']?\s*[:=]\s*)[^\r\n]+/gi, '$1[REDACTED]')
            .replace(/\b(Bearer|Token)\s+[\w.~-]{10,}/gi, '$1 [REDACTED]');
    }
}
class CloudRequestError extends Error {
    kind: CloudFailure['kind'];
    constructor(message: string, kind: CloudFailure['kind']) { super(message); this.kind = kind; }
}
export function retryAfter(response: Pick<Response, 'status' | 'headers'>): number | undefined {
    if (response.status !== 429 && response.status !== 503) return;
    const value = response.headers.get('Retry-After')?.trim() ?? '';
    const ms = /^\d+$/.test(value) ? Number(value) * 1000 : /^[A-Za-z]{3},/.test(value) ? Date.parse(value) - Date.now() : NaN;
    if (!Number.isNaN(ms)) return Math.min(7 * 24 * 60 * 60 * 1000, Math.max(0, ms));
}

export interface CloudBudget extends RequestBudget { beforeSend?: () => Promise<void>; lookup?: LookupFunction }

// One deadline covers all attempts, backoff and permission checks. Never replay writes.
export async function searchWithRetry<T>(pool: PostPool, budget: CloudBudget, lifetime: AbortSignal, attempt: (signal: AbortSignal) => Promise<T>): Promise<T> {
    const deadlineAt = Math.min(budget.deadlineAt ?? Infinity, Date.now() + 15_000);
    const signal = budgetSignal(15_000, { ...budget, deadlineAt }, lifetime);
    for (let retries = 0; ; retries++) {
        signal.throwIfAborted();
        try {
            return await pool.run(signal, async queued => {
                if ((queued || retries > 0) && budget.beforeSend) await withDeadline(deadlineAt, budget.beforeSend);
                signal.throwIfAborted();
                throwIfExpired(deadlineAt);
                return attempt(signal);
            });
        } catch (error) {
            if (!(error instanceof Error)) throw error;
            const { kind, httpStatus, retryAfterMs, businessCode, reason, message } = error as Error & CloudFailure & { retryAfterMs?: number };
            const transient = kind === 'network' || kind === 'timeout'
                || kind === 'http' && [408, 429, 500, 502, 503, 504].includes(httpStatus ?? 0);
            if (retries >= 2 || !transient || signal.aborted || String(businessCode) === '40305'
                || quotaFailure(reason, message)) throw error;
            // Spread retries from simultaneous turns, respecting the server's minimum delay.
            const backoff = (httpStatus === 429 ? 1000 : 100) * 2 ** retries;
            const wait = Math.max(backoff, retryAfterMs ?? 0) + Math.random() * backoff;
            if (Date.now() + wait >= deadlineAt) throw error;
            await delay(wait, undefined, { signal });
        }
    }
}

// A write may wait for admission, but must never be replayed after dispatch.
export function writeOnce<T>(pool: PostPool, budget: CloudBudget, lifetime: AbortSignal, send: (signal: AbortSignal) => Promise<T>) {
    const signal = budgetSignal(15_000, budget, lifetime);
    return pool.run(signal, async queued => {
        if (queued) await budget.beforeSend?.();
        signal.throwIfAborted();
        return send(signal);
    });
}

export class CloudClient extends MemoryPools {
    readonly uploads = new PostPool(1);
    config: Configuration;
    private report?: (failure: CloudFailure) => void;
    private lifetime = new AbortController();
    constructor(config: Configuration, report?: (failure: CloudFailure) => void) { super(); this.config = config; this.report = report; }
    close() { this.lifetime.abort(); super.close(); this.uploads.close(); }
    async call<T = Record<string, unknown>>(endpoint: string, body: unknown, context: CloudContext = {}, budget: CloudBudget = {}): Promise<T> {
        return this.request(endpoint, body, context, budget, 'data');
    }
    /** Structured project tools retain cloud IDs and sources before CLI text projection. */
    async callRaw<T = Record<string, unknown>>(endpoint: string, body: unknown, context: CloudContext = {}, budget: CloudBudget = {}): Promise<T> {
        return this.request(endpoint, body, context, budget, 'structured');
    }
    // Status consumers need the validated cloud envelope, including any response metadata.
    taskStatus(taskId: string) {
        return this.request<{ code: number; data: Record<string, unknown> }>('get/status', { task_id: taskId }, {}, {}, 'envelope');
    }
    private request<T>(endpoint: string, body: unknown, context: CloudContext, budget: CloudBudget,
        projection: 'data' | 'structured' | 'envelope'): Promise<T> {
        const write = endpoint === 'add/message' && !context.batchId;
        if (!write && endpoint !== 'search/memory') return this.send(endpoint, body, context, budget, projection);
        const revision = this.config.revision;
        const send = (signal: AbortSignal) => {
            if (this.config.revision !== revision) throw new Error('Cloud connection changed during the request');
            return this.send<T>(endpoint, body, context, budget, projection, signal);
        };
        return write ? writeOnce(this.writes, budget, this.lifetime.signal, send)
            : searchWithRetry(this.searches, budget, this.lifetime.signal, send);
    }
    private async send<T>(endpoint: string, body: unknown, context: CloudContext, budget: CloudBudget,
        projection: 'data' | 'structured' | 'envelope', admittedSignal?: AbortSignal): Promise<T> {
        const config = { ...this.config.value }, configurationError = connectionError(config);
        if (configurationError) throw Object.assign(new Error(configurationError), { uncertain: false });
        const { apiKey } = config, request = prepareRequest(config, endpoint, body), identity = { ...context };
        let httpStatus: number | null = null, businessCode: string | number | null = null, reason: string | undefined;
        let retryAfterMs: number | undefined;
        const report = (kind: CloudFailure['kind'], message: string) => this.report?.({
            endpoint, method: request.method, url: redactCloudText(request.url, apiKey),
            ...(reason ? { reason } : {}), kind, message: redactCloudText(message, apiKey), httpStatus, businessCode,
            responseBody: null, context: identity,
        });
        let dispatched = false;
        try {
            const signal = admittedSignal ?? budgetSignal(15000, budget, this.lifetime.signal);
            signal.throwIfAborted();
            dispatched = true;
            const pool = endpoint === 'search/memory' ? this.searches
                : endpoint === 'add/message' ? (context.batchId ? this.uploads : this.writes) : undefined;
            const response = pool
                ? await pool.post(request.url, request.headers, request.body, signal, budget.lookup)
                : await fetch(request.url, { method: request.method, headers: request.headers, body: request.body, redirect: 'error', signal });
            httpStatus = response.status;
            retryAfterMs = retryAfter(response);
            const responseBody = await response.text();
            let result: Record<string, any> | undefined;
            try { const parsed = JSON.parse(responseBody); if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) result = parsed; } catch { /* Never forward gateway text. */ }
            businessCode = safeBusinessCode(result?.code);
            if (quotaFailure(result?.reason, result?.message, result?.msg)) reason = 'insufficient_quota';
            if (!response.ok) throw new CloudRequestError('MemOS ' + endpoint + ' HTTP ' + response.status, 'http');
            if (!result || typeof result.code !== 'number' || businessCode === null) throw new CloudRequestError('MemOS ' + endpoint + ' response format is invalid', 'response');
            if (result.code !== 0) throw new CloudRequestError('MemOS ' + endpoint + ' business error ' + businessCode, 'business');
            if (!Object.hasOwn(result, 'data')) throw new CloudRequestError('MemOS ' + endpoint + ' response lacks data', 'response');
            let data: Record<string, any>;
            try { data = responseData(endpoint, result.data, projection === 'structured', body); validateResponse(endpoint, body, data); }
            catch (error) { throw new CloudRequestError(error instanceof Error ? error.message : String(error), 'response'); }
            if (endpoint === 'get/status' && data.status === 'failed') report('processing', 'MemOS cloud task processing failed');
            return (projection === 'envelope' ? { ...result, data } : data) as T;
        } catch (error) {
            if (budget.lookup && (error as NodeJS.ErrnoException)?.code === 'IO_STALLED') throw error;
            // A closed Viewer response cancels its read; it is not a cloud timeout.
            if (endpoint === 'get/memory' && budget.signal?.aborted && budget.signal.reason?.name === 'AbortError')
                throw budget.signal.reason;
            const name = error instanceof Error ? error.name : '';
            const kind = error instanceof CloudRequestError ? error.kind : admittedSignal?.aborted || ['AbortError', 'TimeoutError'].includes(name) ? 'timeout' : 'network';
            const message = error instanceof Error ? error.message : String(error);
            report(kind, message);
            const limitError = endpoint === 'add/message' ? uploadLimitError(businessCode) : undefined;
            const uncertain = dispatched && ['add/message', 'create/space'].includes(endpoint)
                && (!!limitError || ['network', 'timeout', 'response'].includes(kind) || httpStatus !== null && httpStatus >= 500);
            throw Object.assign(new Error(limitError ?? redactCloudText(message, apiKey), { cause: error }), { kind, httpStatus, businessCode, reason, uncertain, ...(retryAfterMs !== undefined ? { retryAfterMs } : {}) });
        }
    }
    async probe(spaceId?: string): Promise<{ ok: boolean; reachable: boolean; verified: boolean; message: string; baseUrl: string }> {
        const config = { ...this.config.value }, common = { baseUrl: config.baseUrl };
        const configurationError = connectionError(config);
        if (configurationError) return { ...common, ok: false, reachable: false, verified: false, message: configurationError };
        try {
            if (spaceId?.trim()) {
                await this.call('get/space', { space_id: spaceId.trim() });
                return { ...common, ok: true, reachable: true, verified: true, message: 'Connection, authentication, and Space read verification succeeded' };
            }
            const headers = cloudHeaders(config);
            const response = await fetch(config.baseUrl, { method: 'GET', headers, redirect: 'error', signal: AbortSignal.any([this.lifetime.signal, AbortSignal.timeout(15000)]) });
            await response.body?.cancel();
            return { ...common, ok: false, reachable: true, verified: false, message: 'Received HTTP ' + response.status + ' response; API protocol and authentication are unverified. Supply an existing Space ID for read-only verification' };
        } catch (error) {
            const status = typeof error === 'object' && error !== null && 'httpStatus' in error ? error.httpStatus : null;
            return { ...common, ok: false, reachable: typeof status === 'number', verified: false, message: redactCloudText(error instanceof Error ? error.message : String(error), config.apiKey) };
        }
    }
}
