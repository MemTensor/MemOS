import type { Configuration } from '../config/config.ts';
import { redactCloudText } from './client.ts';
import { cloudMessages } from './message-ids.ts';

export interface PersonalResult {
    ok: boolean;
    status: string;
    data: unknown;
    error: { message: string } | null;
}
type Input = Record<string, unknown>;
type Operation = { path: string; method?: 'GET' | 'POST'; body?: Input; mutation?: boolean };
const userId = 'memos-cli';
const identity = ['conversation_id', 'agent_id', 'app_id'];
const searchFields = ['query', ...identity, 'memory_limit_number', 'include_preference', 'filter', 'knowledgebase_ids', 'preference_limit_number', 'include_tool_memory', 'tool_memory_limit_number', 'include_skill', 'skill_limit_number', 'relativity'];
const allowed: Record<string, string[]> = {
    'space list': [],
    search: searchFields,
    list: ['page', 'size', 'include_preference', 'include_tool_memory'],
    show: ['memory_id', 'detail'],
    messages: ['conversation_id', 'message_limit_number'],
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
function required(input: Input, ...keys: string[]) {
    for (const key of keys) if (!text(input[key])) throw new Error(`${key} must be a nonempty string`);
}
function encodedId(value: string): string {
    // Existing CLI examples pass an already URL-encoded full ID. Preserve both input forms.
    try { return encodeURIComponent(decodeURIComponent(value)); }
    catch { return encodeURIComponent(value); }
}
function operation(command: string, input: Input): Operation {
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
    if (command === 'messages') body.message_limit_number = Math.min(Number(body.message_limit_number ?? 6), 50);
    if (command === 'extract') body.extraction_types = ['memory', 'preference'];
    if (command === 'rerank') body.model = 'memos-reranker-0.6b';
    if (command === 'kb list-file') { body.page ??= 1; body.page_size ??= 20; }
    return { path: paths[command]!, body, mutation: isPersonalMutation(command) };
}

class PersonalError extends Error {
    readonly uncertain: boolean;
    readonly authentication: boolean;
    constructor(message: string, uncertain = false, authentication = false) {
        super(message); this.uncertain = uncertain; this.authentication = authentication;
    }
}
function redact(message: string, apiKey: string): string {
    return redactCloudText(redactCloudText(message, apiKey), apiKey.trim().replace(/^(?:Token|Bearer)\s+/i, ''));
}
function failure(message: string, status = 'UNAVAILABLE'): PersonalResult {
    return { ok: false, status, data: null, error: { message } };
}

/** Engineering cloud operations issued by the local server. */
export class PersonalCloud {
    config: Configuration;
    private lifetime = new AbortController();
    private active = 0;
    constructor(config: Configuration) { this.config = config; }
    close() { this.lifetime.abort(); }

    private async send(op: Operation, timeout = 15_000): Promise<unknown> {
        const { apiKey, baseUrl } = this.config.value;
        const secret = apiKey.trim();
        if (!secret) throw new PersonalError('API key is not configured; configure the cloud connection first');
        let base: URL;
        try {
            base = new URL(baseUrl);
            if (!['http:', 'https:'].includes(base.protocol) || base.username || base.password || base.search || base.hash) throw new Error();
        } catch { throw new PersonalError('Configure a valid cloud URL through MEMOS_BASE_URL and MEMOS_API_PREFIX'); }
        let path = op.path;
        const prefix = base.pathname.replace(/\/+$/, '');
        if (prefix.endsWith('/v1') && path.startsWith('/v1/')) path = path.slice(3);
        const url = new URL(base.origin + prefix + path);
        const explicit = /^(Token|Bearer)\s/i.test(secret);
        const authValues = explicit ? [secret] : ['Token ' + secret, 'Bearer ' + secret];
        if (this.active >= 4) throw new PersonalError('Cloud service is busy; retry later');
        this.active++;
        try {
            const signal = AbortSignal.any([this.lifetime.signal, AbortSignal.timeout(timeout)]);
            for (const authorization of authValues) {
                let response: Response;
                try {
                    response = await fetch(url, {method: op.method ?? 'POST', headers: {'Content-Type':'application/json', Authorization: authorization},
                        ...(op.body ? {body:JSON.stringify(op.body)} : {}), redirect:'error', signal});
                } catch (error) {
                    throw new PersonalError(error instanceof Error ? error.message : 'Cloud request failed', !!op.mutation);
                }
                let raw: string;
                try { raw = await response.text(); }
                catch { throw new PersonalError('Failed to read the cloud response', !!op.mutation); }
                if ([401,403].includes(response.status)) {
                    if (!explicit && authorization === authValues[0]) continue;
                    throw new PersonalError('API key is invalid or expired', false, true);
                }
                if (!response.ok) throw new PersonalError(`Cloud service HTTP ${response.status}: ${redact(raw,secret).slice(0,2000)}`, !!op.mutation && response.status >= 500);
                let result: unknown;
                try { result = JSON.parse(raw); }
                catch { throw new PersonalError('Cloud response is not valid JSON', !!op.mutation); }
                if (!record(result)) throw new PersonalError('Invalid cloud response format', !!op.mutation);
                if (typeof result.code !== 'number') throw new PersonalError('Cloud response lacks a numeric success code', !!op.mutation);
                if (result.code !== 0) throw new PersonalError('Cloud service error: ' + String(result.message ?? result.msg ?? result.code));
                const statusQuery = op.path === '/get/status';
                const payload = record(result.data) ? result.data : {};
                const status = String(result.status ?? '').toLowerCase();
                const payloadStatus = String(payload.status ?? '').toLowerCase();
                if (statusQuery && payload.task_id !== undefined && payload.task_id !== op.body?.task_id)
                    throw new PersonalError('Returned cloud task_id does not match the query');
                const failedTask = statusQuery && payloadStatus === 'failed';
                if (result.success === false && !failedTask || ['error','fail'].includes(status) || status === 'failed' && !failedTask
                    || !failedTask && (payload.success === false || ['error','failed','fail'].includes(payloadStatus)))
                    throw new PersonalError('Cloud service error: ' + String(result.message ?? result.msg ?? payload.message ?? payloadStatus ?? status));
                return result;
            }
            throw new PersonalError('API key is invalid or expired', false, true);
        } finally { this.active--; }
    }

    async execute(command: string, input: Input): Promise<PersonalResult> {
        let op: Operation;
        try { op = operation(command,input); }
        catch (error) { return failure(redact(error instanceof Error ? error.message : 'Invalid input',this.config.value.apiKey), 'INVALID_INPUT'); }
        const secret = this.config.value.apiKey;
        try {
            const data = await this.send(op);
            const envelope = record(data) ? data : {};
            const payload = record(envelope.data) ? envelope.data : {};
            if (command === 'add' || command === 'feedback') {
                if (!text(payload.task_id)) return {ok:false,status:'UNCERTAIN',data,error:{message:'The cloud returned no valid task_id; check processing outcomes to avoid duplicate submissions'}};
                return {ok:true,status:'ACCEPTED',data,error:null};
            }
            return {ok:true,status:command === 'status' && payload.status === 'failed' ? 'TASK_FAILED' : 'SUCCESS',data,error:null};
        } catch (error) {
            return failure(redact(error instanceof Error ? error.message : 'Cloud service is unavailable',secret), error instanceof PersonalError && error.uncertain ? 'UNCERTAIN' : 'UNAVAILABLE');
        }
    }

    async probe(): Promise<PersonalResult> {
        let last = 'Cloud connection verification failed';
        for (const op of [
            {path:'/v1/ping/',method:'GET'}, {path:'/ping',method:'GET'},
            {path:'/search/memory',body:{query:'ping',user_id:userId,memory_limit_number:1}},
        ] satisfies Operation[]) {
            try { return {ok:true,status:'CONNECTED',data:await this.send(op,5000),error:null}; }
            catch (error) {
                last = redact(error instanceof Error ? error.message : 'Cloud connection verification failed',this.config.value.apiKey);
                if (error instanceof PersonalError && error.authentication) break;
            }
        }
        return failure(last);
    }
}
