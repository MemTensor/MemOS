import { object } from '../adapters/_shared/transcript.ts';
import type { Message } from '../adapters/types.ts';
import { messageRequest } from '../cloud/upload.ts';
import { connectionError, connectionIdentity } from '../config/config.ts';
import type { PluginService } from './service.ts';
import { personalMemory } from './personal.ts';

type Delivery =
    | { spaceId: string; status: 'accepted'; taskId: string }
    | { spaceId: string; status: 'skipped' | 'failed' | 'uncertain'; error: string };

export interface AddResult {
    ok: boolean;
    status: 'ACCEPTED' | 'PARTIAL' | 'UNCERTAIN' | 'UNAVAILABLE' | 'NOT_BOUND' | 'INVALID_INPUT' | 'CONTEXT_MISSING';
    data: { deliveries: Delivery[]; scope?: 'personal'; taskId?: string; response?: unknown } | null;
    error: { message: string } | null;
}

function fail(status: AddResult['status'], message: string): AddResult {
    return { ok: false, status, data: null, error: { message } };
}

function isMessage(value: unknown): value is Message {
    const row = object(value);
    if (typeof row.role !== 'string' || !['user', 'assistant', 'tool', 'system'].includes(row.role)) return false;
    if (Object.keys(row).some(key => !['role', 'content', 'id', 'chat_time', 'role_id', 'role_name', 'name', 'tool_calls', 'tool_call_id'].includes(key))) return false;
    if (['id', 'chat_time', 'role_id', 'role_name', 'name', 'tool_call_id'].some(key => key in row && typeof row[key] !== 'string')) return false;
    if ('tool_calls' in row && !Array.isArray(row.tool_calls)) return false;
    if (typeof row.content !== 'string' && !Array.isArray(row.content)) return false;
    return (typeof row.content === 'string' ? !!row.content.trim() : row.content.length > 0)
        || row.role === 'assistant' && Array.isArray(row.tool_calls) && row.tool_calls.length > 0;
}

function addMessages(body: Record<string, unknown>): Message[] | undefined {
    if (Object.hasOwn(body, 'text') === Object.hasOwn(body, 'input')) return;
    if (Object.hasOwn(body, 'text')) {
        if (typeof body.text !== 'string' || !body.text.trim()) return;
        return [{ role: 'user', content: body.text }];
    }
    const input = object(body.input);
    if (Object.keys(input).some(key => key !== 'messages' && key !== 'conclusions')) return;
    const messages = Object.hasOwn(input, 'messages') ? input.messages : [];
    const conclusions = Object.hasOwn(input, 'conclusions') ? input.conclusions : [];
    if (!Array.isArray(messages) || !messages.every(isMessage) || !Array.isArray(conclusions)
        || !conclusions.every((value): value is string => typeof value === 'string' && !!value.trim())) return;
    const result = [...messages, ...conclusions.map(content => ({ role: 'user', content }))];
    return result.length ? result : undefined;
}

export async function addMemory(service: PluginService, body: Record<string, unknown>): Promise<AddResult> {
    if (!body || typeof body !== 'object' || Array.isArray(body)
        || Object.keys(body).some(key => !['text', 'input', 'spaceId', 'context'].includes(key)))
        return fail('INVALID_INPUT', 'Write request contains unsupported fields');
    const messages = addMessages(body);
    if (!messages) return fail('INVALID_INPUT', 'Provide nonempty text or valid messages/conclusions material');
    if ('spaceId' in body && (typeof body.spaceId !== 'string' || !body.spaceId.trim()))
        return fail('INVALID_INPUT', 'The selected Space ID must not be empty');
    const spaceId = typeof body.spaceId === 'string' ? body.spaceId.trim() : undefined;
    const identity = await service.projectContext(body.context);
    if (!identity) return fail('CONTEXT_MISSING', 'Valid current host identity is missing');
    const { store, cloud, config } = service;
    const { agentType, nativeSessionId, nativeTurnId, cwd } = identity;
    const known = store.row('SELECT objectId FROM sessions WHERE agentType=? AND nativeSessionId=?', agentType, nativeSessionId);
    const scope = known ? store.memory.get(String(known.objectId)) : store.memory.resolve(agentType, cwd, false);
    if (!scope?.spaceIds.length && !spaceId) {
        const result = await personalMemory(service, { command: 'add', input: { messages }, context: body.context });
        const receipt = object(object(result.data).data ?? result.data);
        const status = result.ok ? 'ACCEPTED' : result.status === 'CONTEXT_MISSING' ? 'CONTEXT_MISSING' : result.status === 'UNCERTAIN' ? 'UNCERTAIN' : 'UNAVAILABLE';
        return { ok: result.ok, status, data: { deliveries: [], scope: 'personal',
            ...(typeof receipt.task_id === 'string' ? { taskId: receipt.task_id } : {}), response: result.data }, error: result.error };
    }
    if (!scope || scope.agentType !== agentType || !scope.spaceIds.length || spaceId && !scope.spaceIds.includes(spaceId))
        return fail('NOT_BOUND', 'The current Agent and project are not bound to the selected Space');
    if (scope.connectionId !== connectionIdentity(config.value)) return fail('UNAVAILABLE', 'The binding cloud connection has changed');
    const configurationError = connectionError(config.value);
    if (configurationError) return fail('UNAVAILABLE', configurationError);

    const revision = config.revision;
    // Keep the binding generation as well as the ID. Rebinding the same Space grants a new scope.
    const bindingTime = (id: string) => store.row('SELECT boundAt FROM bindings WHERE objectId=? AND connectionId=? AND spaceId=?',
        scope.id, scope.connectionId, id)?.boundAt;
    const targets = (spaceId ? [spaceId] : scope.spaceIds).map(id => ({ id, boundAt: bindingTime(id) }));
    const session = store.registerSession({ agentType, nativeSessionId, cwd });
    if (session.objectId !== scope.id) return fail('CONTEXT_MISSING', 'The current session project does not match the verified binding');
    const deliveries: Delivery[] = [];
    for (const { id, boundAt } of targets) {
        const currentHost = await service.projectContext(body.context);
        const turn = store.row('SELECT id,completedAt FROM turns WHERE sessionId=? AND nativeKey=turn_key(?)', session.id, nativeTurnId);
        if (!currentHost || turn?.completedAt) {
            if (!deliveries.length) return fail('CONTEXT_MISSING', 'The user turn has ended or changed');
            deliveries.push({ spaceId: id, status: 'skipped', error: 'The current host identity has expired' });
            continue;
        }
        if (revision !== config.revision || store.session(session.id)?.objectId !== scope.id || typeof boundAt !== 'string' || bindingTime(id) !== boundAt) {
            deliveries.push({ spaceId: id, status: 'skipped', error: 'Bindings or configuration have changed' });
            continue;
        }
        try {
            const receipt = await cloud.call<{ task_id: string }>('add/message', messageRequest(config.value.userId, session, id, messages),
                { scopeId: scope.id, projectId: scope.projectId, agentType, sessionId: session.id, conversationId: turn ? String(turn.id) : null, spaceId: id });
            deliveries.push({ spaceId: id, status: 'accepted', taskId: receipt.task_id });
        } catch (error) {
            deliveries.push({ spaceId: id, status: object(error).uncertain ? 'uncertain' : 'failed', error: error instanceof Error ? error.message : 'Write failed' });
        }
    }
    const accepted = deliveries.filter(item => item.status === 'accepted').length;
    const status = accepted === deliveries.length ? 'ACCEPTED' : accepted ? 'PARTIAL'
        : deliveries.some(item => item.status === 'uncertain') ? 'UNCERTAIN' : 'UNAVAILABLE';
    return { ok: status === 'ACCEPTED', status, data: { deliveries },
        error: status === 'ACCEPTED' ? null : { message: 'Acceptance is unconfirmed for some or all targets; check per-Space receipts' } };
}
