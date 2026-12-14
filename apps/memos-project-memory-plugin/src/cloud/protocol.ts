import { personalSearchContent, projectSearchContent } from '../recall/format.ts';
import type { Config } from '../config/config.ts';

export type CloudConnection = Pick<Config, 'baseUrl' | 'authMode' | 'apiKey'>;
export interface PreparedRequest {
    url: string;
    method: 'GET' | 'POST';
    headers: Record<string, string>;
    body?: string;
}

const endpoints = new Set(['create/space', 'get/space', 'add/message', 'get/status', 'search/memory', 'get/memory']);
function object(value: unknown): Record<string, any> {
    return value !== null && typeof value === 'object' && !Array.isArray(value) ? value as Record<string, any> : {};
}

/** Engineering requests keep their public field names and types. */
export function requestBody(endpoint: string, body: unknown): Record<string, unknown> {
    const input = object(body);
    return endpoint === 'create/space' ? { space_name: input.space_name } : { ...input };
}

/** Packing and sending measure the same engineering request. */
export function requestBodyBytes(body: unknown): number {
    return Buffer.byteLength(JSON.stringify(requestBody('add/message', body)), 'utf8');
}

export function prepareRequest(config: CloudConnection, endpoint: string, body: unknown): PreparedRequest {
    if (!endpoints.has(endpoint)) throw new Error('Unknown cloud operation: ' + endpoint);
    const url = new URL(config.baseUrl.replace(/\/+$/, '') + '/' + endpoint);
    const headers: Record<string, string> = { 'Content-Type': 'application/json' };
    const authMode = config.authMode ?? 'token';
    if (authMode !== 'none') headers.Authorization = (authMode === 'bearer' ? 'Bearer ' : 'Token ') + config.apiKey;
    return { url: url.href, method: 'POST', headers, body: JSON.stringify(requestBody(endpoint, body)) };
}

/** The engineering API wraps all operation data in an object. */
export function responseData(endpoint: string, data: unknown, structured = false): Record<string, any> {
    if (!data || typeof data !== 'object' || Array.isArray(data)) throw new Error('MemOS ' + endpoint + ' data format is invalid');
    const result = { ...object(data) };
    if (endpoint === 'search/memory' && !structured) {
        const project = projectSearchContent(result.project_detail_list), personal = personalSearchContent(result);
        return { content: [personal && '个人记忆\n' + personal, project && '项目记忆\n' + project].filter(Boolean).join('\n\n') };
    }
    return result;
}

export function validateResponse(endpoint: string, body: unknown, data: Record<string, any>): void {
    if (endpoint === 'get/memory') {
        if (Object.hasOwn(object(body), 'topic_id')) {
            if (!Array.isArray(data.entry_detail_list)) throw new Error('MemOS get/memory response lacks the category entry list');
        } else if (!Array.isArray(data.topic_detail_list)) throw new Error('MemOS get/memory response lacks the topic list');
    }
    if (endpoint === 'get/status') {
        if (data.task_id !== undefined && data.task_id !== object(body).task_id) throw new Error('MemOS get/status returned a mismatched task ID');
        if (!['running', 'completed', 'failed'].includes(data.status)) throw new Error('MemOS get/status response has an invalid processing status');
        const project = object(object(data.memory_views).project);
        if (project.memory_ids !== undefined && (!Array.isArray(project.memory_ids) || project.memory_ids.some((value: unknown) => typeof value !== 'string' || !value.trim()))) throw new Error('MemOS get/status has invalid topic IDs');
    }
    if (endpoint === 'add/message' && (data.success !== true || typeof data.task_id !== 'string' || !data.task_id.trim())) throw new Error('Upload lacks acceptance confirmation or task_id');
    if (endpoint === 'create/space' && (typeof data.space_id !== 'string' || !data.space_id.trim())) throw new Error('Creation response lacks a valid Space ID; check the cloud outcome before creating again');
    if (endpoint === 'get/space' && (typeof data.space_id !== 'string' || !data.space_id.trim() || data.space_id !== object(body).space_id)) throw new Error('Space response lacks a matching Space ID');
}
