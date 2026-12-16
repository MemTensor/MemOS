import { connectionError, type Configuration } from '../config/config.ts';
import { cloudHeaders, prepareRequest, responseData, validateResponse } from './protocol.ts';
import { budgetSignal, type RequestBudget } from '../adapters/_shared/deadline.ts';

// A token error can arrive after the cloud has already stored the submitted messages.
export function uploadLimitError(code: unknown): string | undefined {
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
export function redactCloudText(text: string, apiKey: string): string {
    const key = apiKey.trim().replace(/^(?:Token|Bearer)\s+/i, '');
    const safe = key ? text.replaceAll(key, '[REDACTED]') : text;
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
export class CloudClient {
    config: Configuration;
    private report?: (failure: CloudFailure) => void;
    private lifetime = new AbortController();
    private activeRequests = 0;
    private waiters = new Set<() => void>();

    get freeRequests() { return 4 - this.activeRequests; }

    nextRelease() {
        return new Promise<void>(resolve => this.waiters.add(resolve));
    }

    private acquire() {
        this.lifetime.signal.throwIfAborted();
        if (!this.freeRequests) throw new Error('Cloud service is busy; retry later');
        this.activeRequests++;
    }

    private notifyReleased() {
        for (const wake of this.waiters) wake();
        this.waiters.clear();
    }

    private release() {
        this.activeRequests--;
        this.notifyReleased();
    }
    constructor(config: Configuration, report?: (failure: CloudFailure) => void) { this.config = config; this.report = report; }
    close() { this.lifetime.abort(); this.notifyReleased(); }
    async call<T = Record<string, unknown>>(endpoint: string, body: unknown, context: CloudContext = {}, budget: RequestBudget = {}): Promise<T> {
        return this.request(endpoint, body, context, budget, 'data');
    }
    /** Structured project tools retain cloud IDs and sources before CLI text projection. */
    async callRaw<T = Record<string, unknown>>(endpoint: string, body: unknown, context: CloudContext = {}, budget: RequestBudget = {}): Promise<T> {
        return this.request(endpoint, body, context, budget, 'structured');
    }
    // Status consumers need the validated cloud envelope, including any response metadata.
    taskStatus(taskId: string) {
        return this.request<{ code: number; data: Record<string, unknown> }>('get/status', { task_id: taskId }, {}, {}, 'envelope');
    }
    private async request<T>(endpoint: string, body: unknown, context: CloudContext, budget: RequestBudget,
        projection: 'data' | 'structured' | 'envelope'): Promise<T> {
        const config = { ...this.config.value }, configurationError = connectionError(config);
        if (configurationError) throw Object.assign(new Error(configurationError), { uncertain: false });
        const { apiKey } = config, request = prepareRequest(config, endpoint, body), identity = { ...context };
        let responseBody: string | null = null, httpStatus: number | null = null, businessCode: string | number | null = null, reason: string | undefined;
        let retryAfterMs: number | undefined;
        const report = (kind: CloudFailure['kind'], message: string) => this.report?.({
            endpoint, method: request.method, url: redactCloudText(request.url, apiKey),
            ...(reason ? { reason } : {}), kind, message: redactCloudText(message, apiKey), httpStatus, businessCode,
            responseBody: responseBody === null ? null : redactCloudText(responseBody, apiKey), context: identity,
        });
        try { this.acquire(); }
        catch (error) { throw Object.assign(error as Error, { uncertain: false }); }
        let dispatched = false;
        try {
            const signal = budgetSignal(15000, budget, this.lifetime.signal);
            signal.throwIfAborted();
            dispatched = true;
            const response = await fetch(request.url, { method: request.method, headers: request.headers, body: request.body, redirect: 'error', signal });
            httpStatus = response.status;
            if (httpStatus === 429) {
                const value = response.headers.get('Retry-After')?.trim() ?? '';
                const delay = /^\d+$/.test(value) ? Number(value) * 1000 : /^[A-Za-z]{3},/.test(value) ? Date.parse(value) - Date.now() : NaN;
                if (!Number.isNaN(delay)) retryAfterMs = Math.min(7 * 24 * 60 * 60 * 1000, Math.max(0, delay));
            }
            responseBody = await response.text();
            let result: Record<string, any> | undefined;
            try { const parsed = JSON.parse(responseBody); if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) result = parsed; } catch { /* Keep non-JSON gateway responses. */ }
            if (typeof result?.code === 'number' || typeof result?.code === 'string') businessCode = result.code;
            if (typeof result?.reason === 'string') reason = redactCloudText(result.reason, apiKey);
            const description = result?.message ?? result?.msg;
            const detail = typeof description === 'string' ? ': ' + description.slice(0, 2000) : '';
            if (!response.ok) throw new CloudRequestError('MemOS ' + endpoint + ' HTTP ' + response.status + detail, 'http');
            if (!result || typeof result.code !== 'number') throw new CloudRequestError('MemOS ' + endpoint + ' response format is invalid', 'response');
            if (result.code !== 0) throw new CloudRequestError('MemOS ' + endpoint + ' business error ' + result.code + detail, 'business');
            if (!Object.hasOwn(result, 'data')) throw new CloudRequestError('MemOS ' + endpoint + ' response lacks data', 'response');
            let data: Record<string, any>;
            try { data = responseData(endpoint, result.data, projection === 'structured', body); validateResponse(endpoint, body, data); }
            catch (error) { throw new CloudRequestError(error instanceof Error ? error.message : String(error), 'response'); }
            if (endpoint === 'get/status' && data.status === 'failed') report('processing', 'MemOS cloud task processing failed');
            return (projection === 'envelope' ? { ...result, data } : data) as T;
        } catch (error) {
            const name = error instanceof Error ? error.name : '';
            const kind = error instanceof CloudRequestError ? error.kind : ['AbortError', 'TimeoutError'].includes(name) ? 'timeout' : 'network';
            const message = error instanceof Error ? error.message : String(error);
            report(kind, message);
            const limitError = endpoint === 'add/message' ? uploadLimitError(businessCode) : undefined;
            const uncertain = dispatched && ['add/message', 'create/space'].includes(endpoint)
                && (!!limitError || ['network', 'timeout', 'response'].includes(kind) || httpStatus !== null && httpStatus >= 500);
            throw Object.assign(new Error(limitError ?? redactCloudText(message, apiKey), { cause: error }), { kind, httpStatus, businessCode, reason, uncertain, ...(retryAfterMs !== undefined ? { retryAfterMs } : {}) });
        } finally { this.release(); }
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
            this.acquire();
            try {
                const response = await fetch(config.baseUrl, { method: 'GET', headers, redirect: 'error', signal: AbortSignal.any([this.lifetime.signal, AbortSignal.timeout(15000)]) });
                await response.body?.cancel();
                return { ...common, ok: false, reachable: true, verified: false, message: 'Received HTTP ' + response.status + ' response; API protocol and authentication are unverified. Supply an existing Space ID for read-only verification' };
            } finally { this.release(); }
        } catch (error) {
            const status = typeof error === 'object' && error !== null && 'httpStatus' in error ? error.httpStatus : null;
            return { ...common, ok: false, reachable: typeof status === 'number', verified: false, message: redactCloudText(error instanceof Error ? error.message : String(error), config.apiKey) };
        }
    }
}
