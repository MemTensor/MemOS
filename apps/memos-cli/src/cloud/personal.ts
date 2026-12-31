import { MemoryPools } from './search-pool.ts';
import { createHash } from 'node:crypto';
import { connectionError, type Configuration } from '../config/config.ts';
import { cloudHeaders } from './protocol.ts';
import { operationFailure, type ErrorDetail } from './errors.ts';
import { quotaFailure, safeBusinessCode, redactCloudText, retryAfter, searchWithRetry, writeOnce, uploadLimitError, type CloudFailure, type CloudBudget } from './client.ts';
import { cloudMessages } from './message-ids.ts';

export const defaultMessageLimit = 20;
export interface PersonalResult {
    ok: boolean;
    status: string;
    data: unknown;
    error: ErrorDetail | null;
}
type Input = Record<string, unknown>;
type Operation = { path: string; method?: 'GET' | 'POST'; body?: Input; mutation?: boolean };
const identity = ['conversation_id', 'agent_id', 'app_id'];
const searchFields = ['query', ...identity, 'memory_limit_number', 'include_preference', 'filter', 'knowledgebase_ids', 'preference_limit_number', 'include_tool_memory', 'tool_memory_limit_number', 'include_skill', 'skill_limit_number', 'relativity'];
const allowed: Record<string, string[]> = {
    'space list': [],
    search: searchFields,
    list: ['page', 'size', 'include_preference', 'include_tool_memory'],
    show: ['memory_id', 'detail'],
    messages: ['conversation_id', 'message_limit_number', 'result_ref'],
    add: ['messages', ...identity, 'allow_knowledgebase_ids', 'tags', 'info', 'allow_public', 'async_mode'],
    status: ['task_id'],
    extract: ['messages', 'conversation_id', 'agent_id'],
    feedback: ['feedback_content', ...identity, 'allow_knowledgebase_ids'],
    delete: ['memory_ids', 'all'],
    rerank: ['query', 'documents', 'top_n'],
    chat: ['query', ...identity, 'memory_limit_number', 'preference_limit_number', 'include_preference', 'knowledgebase_ids', 'allow_public'],
    'kb create': ['knowledgebase_name', 'knowledgebase_description'],
    'kb remove': ['knowledgebase_id'],
    'kb add-file': ['knowledgebase_id', 'file'],
    'kb get-file': ['file_ids'],
    'kb list-file': ['knowledgebase_id', 'page', 'page_size', 'type'],
    'kb delete-file': ['knowledgebase_id', 'file_ids'],
};
const paths: Record<string, string> = {
    'space list': '/list/space',
    search: '/search/memory', list: '/get/memory', messages: '/get/message', add: '/add/message', status: '/get/status',
    extract: '/extract/memory', feedback: '/add/feedback', delete: '/delete/memory', rerank: '/rerank', chat: '/chat',
    'kb create': '/create/knowledgebase', 'kb remove': '/delete/knowledgebase', 'kb add-file': '/add/knowledgebase-file',
    'kb get-file': '/get/knowledgebase-file', 'kb list-file': '/get/knowledgebase-file', 'kb delete-file': '/delete/knowledgebase-file',
};
const mutations = new Set(['add', 'feedback', 'delete', 'kb create', 'kb remove', 'kb add-file', 'kb delete-file']);
export const isPersonalMutation = (command: string) => mutations.has(command);
const booleanFields = new Set(['include_preference', 'include_tool_memory', 'include_skill', 'allow_public', 'async_mode', 'all']);
const numberFields = new Set(['page', 'size', 'page_size', 'memory_limit_number', 'preference_limit_number', 'tool_memory_limit_number', 'skill_limit_number', 'message_limit_number', 'top_n']);
const stringArrays = new Set(['memory_ids', 'file_ids', 'knowledgebase_ids', 'allow_knowledgebase_ids', 'tags', 'documents']);

function record(value: unknown): value is Input {
    return !!value && typeof value === 'object' && !Array.isArray(value);
}
function text(value: unknown): value is string { return typeof value === 'string' && !!value.trim(); }
export function accountSpaceList(data: unknown): unknown[] | undefined {
    const payload = record(data) ? data.data : undefined;
    const list = record(payload) ? payload.list : payload;
    return Array.isArray(list) ? list : undefined;
}

// Cloud may project a call-only assistant message as the literal string "[]".
function hasSourceContent(row: Input): boolean {
    const value = row.content;
    if (typeof value === 'string') return !!value.trim() && value.trim() !== '[]';
    return Array.isArray(value) ? value.length > 0 : value != null;
}
// Cloud may render a tool result as assistant text. Recognize the MemOS response
// envelope only, allowing the cloud text block and one legacy adapter wrapper.
function historyResult(row: Input): boolean {
    if (row.role !== 'assistant' && row.role !== 'tool') return false;
    let value = row.content;
    for (let depth = 0; depth <= 2; depth++) {
        if (typeof value === 'string') {
            if (!/^\s*[\[{]/.test(value)) return false;
            try { value = JSON.parse(value); }
            catch {
                // The first part of an older split result can end inside a JSON string.
                // Inspect just its header. Never alter the original or unescape arbitrary text.
                const header = String(value).slice(0, 512);
                const prefix = '[{"type":"text","text":"';
                const start = header.startsWith(prefix) ? header.slice(prefix.length).replaceAll('\\"','"') : header;
                return /^\{"ok":true,"status":"OK","data":\{"conversation_id":"[^"]+","messages":\[/.test(start)
                    || /^\{"ok":true,"status":"SUCCESS","data":\{[^{}]*"data":\{"message_detail_list":\[/.test(start);
            }
        }
        if (Array.isArray(value) && value.length === 1 && value[0]?.type === 'text') {
            value = value[0].text;
            continue;
        }
        if (!record(value) || value.ok !== true || !record(value.data)) return false;
        const data = value.data;
        if (value.status === 'OK') return text(data.conversation_id) && Array.isArray(data.messages);
        return value.status === 'SUCCESS' && data.code === 0 && record(data.data)
            && Array.isArray(data.data.message_detail_list ?? data.data.message_list ?? data.data.messages);
    }
    return false;
}
function sourceRowId(row: Input): string | number | undefined {
    for (const id of [row.message_id, row.messageId, row.id])
        if (text(id) || typeof id === 'number' && Number.isSafeInteger(id)) return id;
}
function sourceDigest(row: Input): string {
    // Keep the exact text and call structure. Space and insertion time vary across copies.
    return createHash('sha256').update(JSON.stringify([
        row.content, row.tool_calls, row.function_call, row.arguments, row.reasoning_content, row.reasoning, row.thinking,
    ])).digest('hex');
}
function sourceMessages(payload: Input, conversation: string, reference?: string): boolean {
    let matched = false;
    for (const field of ['message_detail_list', 'messages', 'message_list']) {
        const rows = payload[field];
        if (!Array.isArray(rows)) continue;
        const positions = new Map<string, number>();
        const candidates = new Map<string, Input | Set<string>>();
        const selected = [];
        for (const row of rows) {
            if (!record(row) || !(text(row.chat_time) || Number.isFinite(row.chat_time))) {
                selected.push(row);
                continue;
            }
            const id = sourceRowId(row);
            const scope = row.conversation_id ?? conversation;
            if (id !== undefined) {
                const key = JSON.stringify([scope, row.chat_time, id]);
                const index = positions.get(key);
                if (index !== undefined) {
                    if (!hasSourceContent(selected[index]) && hasSourceContent(row)) selected[index] = row;
                    continue;
                }
                positions.set(key, selected.length);
            } else if (text(row.role) && (hasSourceContent(row) || Array.isArray(row.tool_calls) && row.tool_calls.length)) {
                const key = JSON.stringify([scope, row.chat_time, row.role, row.role_id, row.role_name, row.name,
                    row.tool_call_id ?? row.toolCallId ?? row.tool_use_id ?? row.call_id]);
                let prior = candidates.get(key);
                // Hash only when another ID-less row shares this timestamp and owner.
                if (!prior) candidates.set(key, row);
                else {
                    if (!(prior instanceof Set)) {
                        prior = new Set([sourceDigest(prior)]);
                        candidates.set(key, prior);
                    }
                    const digest = sourceDigest(row);
                    if (prior.has(digest)) continue;
                    prior.add(digest);
                }
            }
            selected.push(row);
        }
        payload[field] = selected.flatMap(row => {
            if (!record(row) || !historyResult(row)) return reference ? [] : [row];
            const original = typeof row.content === 'string' ? row.content : JSON.stringify(row.content);
            const identity = [conversation, row.chat_time, row.role];
            const id = sourceRowId(row);
            if (id !== undefined) identity.push(id);
            const digest = createHash('sha256').update(JSON.stringify(identity)).update(original).digest('hex');
            const result_ref = 'sha256:' + digest;
            if (reference) {
                if (reference !== result_ref || matched) return [];
                matched = true;
                return [row];
            }
            return [{ ...row, content: { type: 'memos_history_result', result_ref, original_bytes: Buffer.byteLength(original) } }];
        });
    }
    return !reference || matched;
}
function required(input: Input, ...keys: string[]) {
    for (const key of keys) if (!text(input[key])) throw new Error(`${key} must be a nonempty string`);
}
function encodedId(value: string): string {
    // Existing CLI examples pass an already URL-encoded full ID. Preserve both input forms.
    try { return encodeURIComponent(decodeURIComponent(value)); }
    catch { return encodeURIComponent(value); }
}
function operation(command: string, input: Input, userId: string): Operation {
    const fields = Object.hasOwn(allowed, command) ? allowed[command] : undefined;
    if (!fields || !record(input)) throw new Error('Unsupported personal-memory command or input');
    if (command === 'add' && Array.isArray(input.messages) && input.messages.every(record))
        input = { ...input, messages: cloudMessages(input.messages) };
    for (const [key, value] of Object.entries(input)) {
        if (!fields.includes(key)) throw new Error(`Unsupported argument: ${key}`);
        if (booleanFields.has(key)) {
            if (typeof value !== 'boolean') throw new Error(`${key} must be a boolean`);
        } else if (numberFields.has(key)) {
            if (!Number.isSafeInteger(value) || Number(value) < 1) throw new Error(`${key} must be a positive integer`);
        } else if (stringArrays.has(key)) {
            if (!Array.isArray(value) || !value.length || !value.every(text)) throw new Error(`${key} must be a nonempty array of strings`);
        } else if (key === 'messages') {
            if (!Array.isArray(value) || !value.length || !value.every(message => record(message)
                && ['user', 'assistant', 'tool', 'system'].includes(String(message.role))
                && (text(message.content) || Array.isArray(message.content) && message.content.length > 0
                    || message.role === 'assistant' && Array.isArray(message.tool_calls) && message.tool_calls.length > 0)))
                throw new Error('messages must be a nonempty array of valid messages');
        } else if (key === 'file') {
            if (!Array.isArray(value) || !value.length || !value.every(file => record(file) && Object.keys(file).length === 1 && text(file.content)))
                throw new Error('file must be a nonempty array of objects containing content');
        } else if (key === 'filter' || key === 'info') {
            if (!record(value)) throw new Error(`${key} must be an object`);
        } else if (key === 'relativity') {
            if (typeof value !== 'number' || !Number.isFinite(value)) throw new Error('relativity must be a finite number');
        } else if (!text(value)) throw new Error(`${key} must be a nonempty string`);
    }
    const body: Input = { ...input };
    if (['extract', 'feedback', 'chat', 'messages'].includes(command)) required(body, 'conversation_id');
    if (command === 'list' && Number(body.size ?? 10) > 50) throw new Error('size must not exceed 50');
    if (['search', 'chat', 'rerank'].includes(command)) required(body, 'query');
    if (['add', 'extract'].includes(command) && !body.messages) throw new Error('messages is required');
    if (command === 'feedback') required(body, 'feedback_content');
    if (command === 'status') required(body, 'task_id');
    if (command.startsWith('kb ') && !['kb create', 'kb get-file'].includes(command)) required(body, 'knowledgebase_id');
    if (command === 'kb create') required(body, 'knowledgebase_name');
    if (['kb get-file', 'kb delete-file'].includes(command) && !body.file_ids) throw new Error('file_ids is required');
    if (command === 'kb add-file' && !body.file) throw new Error('file is required');
    if (command === 'rerank' && !body.documents) throw new Error('documents is required');
    if (command === 'show') {
        required(body, 'memory_id');
        return { path: '/v1/get/memory/' + encodedId(String(body.memory_id)), method: 'GET' };
    }
    if (command === 'delete') {
        if (Object.hasOwn(body, 'memory_ids') === (body.all === true)) throw new Error('Deletion requires either memory_ids or all=true');
        delete body.all;
        if (!body.memory_ids) body.user_id = userId;
    }
    if (['search', 'list', 'messages', 'add', 'extract', 'feedback', 'chat'].includes(command)) body.user_id = userId;
    if (command === 'search') {
        body.memory_limit_number ??= 9;
        body.include_preference ??= true;
        body.tool_memory_limit_number ??= 6;
        body.skill_limit_number ??= 6;
    }
    if (command === 'chat') { body.memory_limit_number ??= 9; body.preference_limit_number ??= 9; }
    if (command === 'messages') {
        if (body.result_ref !== undefined && !/^sha256:[a-f0-9]{64}$/.test(String(body.result_ref))) throw new Error('Invalid history result reference');
        body.message_limit_number = Math.min(Number(body.message_limit_number ?? defaultMessageLimit), 50);
        delete body.result_ref;
    }
    if (command === 'extract') body.extraction_types = ['memory', 'preference'];
    if (command === 'rerank') body.model = 'memos-reranker-0.6b';
    if (command === 'kb list-file') { body.page ??= 1; body.page_size ??= 20; }
    return { path: paths[command]!, body, mutation: isPersonalMutation(command) };
}

function failure(message: string, status = 'UNAVAILABLE'): PersonalResult {
    return { ok: false, status, data: null, error: { message } };
}

export class PersonalCloud {
    config: Configuration;
    private lifetime = new AbortController();
    private report?: (failure: CloudFailure) => void;
    private readonly pools: MemoryPools;
    private readonly ownsPool: boolean;
    constructor(config: Configuration, report?: (failure: CloudFailure) => void, pools?: MemoryPools) {
        this.pools = pools ?? new MemoryPools();
        this.ownsPool = !pools;
        this.config = config;
        this.report = report;
    }
    close() { this.lifetime.abort(); if (this.ownsPool) this.pools.close(); }

    private async send(op: Operation, signal = AbortSignal.any([this.lifetime.signal, AbortSignal.timeout(15_000)]), lookup?: CloudBudget['lookup']): Promise<unknown> {
        const config = this.config.value;
        const { apiKey, baseUrl } = config;
        const secret = apiKey.trim();
        const configurationError = connectionError(config);
        if (configurationError) throw new Error(configurationError);
        let base: URL;
        try {
            base = new URL(baseUrl);
            if (!['http:', 'https:'].includes(base.protocol) || base.username || base.password || base.search || base.hash) throw new Error();
        } catch { throw new Error('Configure a valid cloud URL through MEMOS_BASE_URL and MEMOS_API_PREFIX'); }
        let path = op.path;
        const prefix = base.pathname.replace(/\/+$/, '');
        if (prefix.endsWith('/v1') && path.startsWith('/v1/')) path = path.slice(3);
        const url = new URL(base.origin + prefix + path);
        const method = op.method ?? 'POST';
        const endpoint = method === 'GET' && path.includes('/get/memory/') ? 'get/memory' : path.replace(/^\//, '');
        let httpStatus: number | null = null, businessCode: string | number | null = null;
        let reason: string | undefined;
        let kind: CloudFailure['kind'] = 'network';
        let retryAfterMs: number | undefined;
        try {
            const headers = cloudHeaders(config), body = op.body ? JSON.stringify(op.body) : undefined;
            const pool = op.path === paths.search ? this.pools.searches
                : op.path === paths.add || op.path === paths.feedback ? this.pools.writes : undefined;
            const response = pool
                ? await pool.post(url, headers, body, signal, lookup)
                : await fetch(url, {method, headers, body, redirect:'error', signal});
            httpStatus = response.status;
            retryAfterMs = retryAfter(response);
            const raw = await response.text();
            kind = response.ok ? 'response' : 'http';
            let result: unknown;
            try { result = JSON.parse(raw); } catch { /* Never forward a gateway body. */ }
            if (record(result)) {
                businessCode = safeBusinessCode(result.code);
                if (quotaFailure(result.reason, result.message, result.msg)) reason = 'insufficient_quota';
            }
            if (!response.ok) throw new Error('MemOS ' + endpoint + ' HTTP ' + httpStatus);
            if (!record(result) || typeof result.code !== 'number' || businessCode === null) throw new Error('Invalid cloud response format');
            if (result.code !== 0) {
                kind = 'business';
                throw new Error('MemOS ' + endpoint + ' business error ' + businessCode);
            }
            const statusQuery = op.path === '/get/status';
            const payload = record(result.data) ? result.data : {};
            const status = String(result.status ?? '').toLowerCase();
            const payloadStatus = String(payload.status ?? '').toLowerCase();
            if (statusQuery && payload.task_id !== undefined && payload.task_id !== op.body?.task_id)
                throw new Error('Returned cloud task_id does not match the query');
            const failedTask = statusQuery && payloadStatus === 'failed';
            if (!failedTask && (result.success === false || ['error','fail','failed'].includes(status)
                || payload.success === false || ['error','failed','fail'].includes(payloadStatus))) {
                kind = 'business';
                throw new Error('Cloud service error');
            }
            return result;
        } catch (error) {
            if (lookup && (error as NodeJS.ErrnoException)?.code === 'IO_STALLED') throw error;
            if ((op.path === paths.search && signal.aborted) || (error instanceof Error && ['AbortError','TimeoutError'].includes(error.name))) kind = 'timeout';
            const limitError = op.path === paths.add ? uploadLimitError(businessCode) : undefined;
            const uncertain = !!op.mutation && (!!limitError || ['network','timeout','response'].includes(kind)
                || httpStatus !== null && httpStatus >= 500);
            const message = redactCloudText(limitError ?? (error instanceof Error ? error.message : 'Cloud request failed'), secret);
            // Do not persist a personal response body or a detail ID from the URL.
            this.report?.({endpoint, method, kind, message, httpStatus, businessCode, responseBody:null, context:{}});
            throw Object.assign(new Error(message), {kind,httpStatus,businessCode,reason,uncertain,retryAfterMs});
        }
    }

    async execute(command: string, input: Input, budget: CloudBudget = {}): Promise<PersonalResult> {
        let op: Operation;
        try { op = operation(command, input, this.config.value.uploadUserId); }
        catch (error) { return failure(redactCloudText(error instanceof Error ? error.message : 'Invalid input',this.config.value.apiKey), 'INVALID_INPUT'); }
        const secret = this.config.value.apiKey;
        try {
            const revision = this.config.revision;
            const send = (signal: AbortSignal) => {
                if (revision !== this.config.revision) throw new Error('Cloud connection changed during the request');
                return this.send(op, signal, budget.lookup);
            };
            const data = command === 'search' ? await searchWithRetry(this.pools.searches, budget, this.lifetime.signal, send)
                : command === 'add' || command === 'feedback' ? await writeOnce(this.pools.writes, budget, this.lifetime.signal, send)
                : await this.send(op);
            if (!op.mutation && op.body?.user_id !== undefined && op.body.user_id !== this.config.value.uploadUserId)
                return failure('Cloud username changed during the request');
            const envelope = record(data) ? data : {};
            const payload = record(envelope.data) ? envelope.data : {};
            if (command === 'messages' && !sourceMessages(record(envelope.data) ? envelope.data : envelope,
                String(input.conversation_id), input.result_ref as string | undefined))
                return failure('The referenced result is not in this authorized response. Repeat the source query with the original limit.', 'NOT_FOUND');
            if (command === 'add' || command === 'feedback') {
                if (!text(payload.task_id)) return {ok:false,status:'UNCERTAIN',data,error:{message:'The cloud returned no valid task_id; check processing outcomes to avoid duplicate submissions'}};
                return {ok:true,status:'ACCEPTED',data,error:null};
            }
            return {ok:true,status:command === 'status' && payload.status === 'failed' ? 'TASK_FAILED' : 'SUCCESS',data,error:null};
        } catch (error) {
            if (budget.lookup && ['IO_BUSY','IO_STALLED'].includes((error as NodeJS.ErrnoException)?.code ?? '')) throw error;
            return operationFailure(error, redactCloudText(error instanceof Error ? error.message : 'Cloud service is unavailable', secret), command === 'show');
        }
    }

    async probe(): Promise<PersonalResult> {
        const revision = this.config.revision;
        let last = failure('Cloud connection verification failed');
        for (const op of [
            {path:'/v1/ping/',method:'GET'}, {path:'/ping',method:'GET'},
            {path:'/search/memory',body:{query:'ping',user_id:this.config.value.uploadUserId,memory_limit_number:1}},
        ] satisfies Operation[]) {
            try {
                const signal = AbortSignal.any([this.lifetime.signal, AbortSignal.timeout(5000)]);
                const data = op.path === paths.search ? await this.pools.searches.run(signal, () => {
                    if (revision !== this.config.revision) throw new Error('Cloud connection changed during the request');
                    return this.send(op, signal);
                }) : await this.send(op, signal);
                return {ok:true,status:'CONNECTED',data,error:null};
            } catch (error) {
                last = operationFailure(error, redactCloudText(error instanceof Error ? error.message : 'Cloud connection verification failed',this.config.value.apiKey));
                if (['UNAUTHENTICATED','FORBIDDEN'].includes(last.status)) break;
            }
        }
        return last;
    }
}
