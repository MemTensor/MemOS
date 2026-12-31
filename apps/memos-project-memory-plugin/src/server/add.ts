import { object } from '../adapters/_shared/transcript.ts';
import type { Message } from '../adapters/types.ts';
import { isCloudStatus, operationFailure, type CloudStatus, type ErrorDetail, type Failure } from '../cloud/errors.ts';
import { explicitMessageRequest } from '../cloud/upload.ts';
import { connectionError, connectionIdentity } from '../config/config.ts';
import type { PluginService } from './service.ts';
import { projectAccess } from './memory-access.ts';
import { contextScope, personalMemory } from './personal.ts';

type Delivery =
    | { spaceId: string; status: 'accepted'; taskId: string }
    | { spaceId: string; status: 'skipped' | 'failed' | 'uncertain'; error: string; failure?: ErrorDetail };

export interface AddResult {
    ok: boolean;
    status: 'ACCEPTED' | 'PARTIAL' | CloudStatus | 'OUT_OF_SCOPE' | 'NOT_BOUND' | 'INVALID_INPUT' | 'CONTEXT_MISSING';
    data: { deliveries: Delivery[]; scope?: 'personal'; taskId?: string; response?: unknown } | null;
    error: ErrorDetail | null;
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

interface ProjectWrite {
    scopeId: string;
    assertBindings(): void;
}

export async function addMemory(service: PluginService, body: Record<string, unknown>, project?: ProjectWrite): Promise<AddResult> {
    if (!body || typeof body !== 'object' || Array.isArray(body)
        || Object.keys(body).some(key => !['text', 'input', 'spaceId', 'context'].includes(key)))
        return fail('INVALID_INPUT', 'Write request contains unsupported fields');
    const messages = addMessages(body);
    if (!messages) return fail('INVALID_INPUT', 'Provide nonempty text or valid messages/conclusions material');
    if ('spaceId' in body && (typeof body.spaceId !== 'string' || !body.spaceId.trim()))
        return fail('INVALID_INPUT', 'The selected Space ID must not be empty');
    const spaceId = typeof body.spaceId === 'string' ? body.spaceId.trim() : undefined;
    if (service.spaceAccess.inFlight && !await service.spaceAccess.settle())
        return fail('UNAVAILABLE', 'Cloud connection changed during the request');
    const identity = await service.projectContext(body.context);
    if (!identity) return fail('CONTEXT_MISSING', 'Valid current host identity is missing');
    const { store, cloud, config } = service;
    const { agentType, nativeSessionId, nativeTurnId, cwd } = identity;
    const scope = contextScope(service, identity);
    // Project-only callers must never fall back to personal memory if bindings changed.
    if (project) {
        if (scope?.id !== project.scopeId || !scope.spaceIds.length) return fail('NOT_BOUND', 'Project binding changed');
        project.assertBindings();
    }
    if (store.revokedSession(agentType, nativeSessionId) || (!scope?.spaceIds.length && store.revokedProject(agentType, cwd, nativeSessionId))) return fail('NOT_BOUND', 'Project Space access has been revoked');
    if (!scope?.spaceIds.length && !spaceId) {
        const result = await personalMemory(service, { command: 'add', input: { messages }, context: body.context });
        const receipt = object(object(result.data).data ?? result.data);
        const status = result.ok ? 'ACCEPTED' : result.status === 'CONTEXT_MISSING' ? 'CONTEXT_MISSING' : isCloudStatus(result.status) ? result.status : 'UNAVAILABLE';
        return { ok: result.ok, status, data: { deliveries: [], scope: 'personal',
            ...(typeof receipt.task_id === 'string' ? { taskId: receipt.task_id } : {}), response: result.data }, error: result.error };
    }
    if (!scope || scope.agentType !== agentType || !scope.spaceIds.length)
        return fail('NOT_BOUND', 'The current Agent and project are not bound to the selected Space');
    if (spaceId && !scope.spaceIds.includes(spaceId)) return fail('OUT_OF_SCOPE', 'Space is outside the current project');
    if (scope.connectionId !== connectionIdentity(config.value)) return fail('UNAVAILABLE', 'The binding cloud connection has changed');
    const configurationError = connectionError(config.value);
    if (configurationError) return fail('UNAVAILABLE', configurationError);

    const revision = config.revision;
    // Keep the binding generation as well as the ID. Rebinding the same Space grants a new scope.
    const bindingTime = (id: string) => store.row('SELECT boundAt FROM bindings WHERE objectId=? AND connectionId=? AND spaceId=?',
        scope.id, scope.connectionId, id)?.boundAt;
    const targets = (spaceId ? [spaceId] : scope.spaceIds).map(id => ({ id, boundAt: bindingTime(id) }));
    if (targets.every(target => service.spaceAccess.blocked(target.id)))
        return fail('UNAVAILABLE', 'Space access could not be verified');
    const { assertCurrentContext } = projectAccess(service, scope, () => service.projectContext(body.context), targets.map(t => t.id));
    const session = store.registerSession({ agentType, nativeSessionId, cwd });
    if (session.objectId !== scope.id) return fail('CONTEXT_MISSING', 'The current session project does not match the verified binding');
    // Keep the existing receipt table so pre-upgrade MCP tasks remain queryable.
    const insert = store.db.prepare('INSERT INTO mcp_submissions(scopeId,connectionId,spaceId,status,createdAt) VALUES(?,?,?,?,?)');
    const update = store.db.prepare('UPDATE mcp_submissions SET taskId=?,status=?,createdAt=coalesce(?,createdAt) WHERE id=?');
    const deliveries: Delivery[] = [];
    let singleFailure: Failure | undefined;
    for (const { id, boundAt } of targets) {
        if (service.spaceAccess.inFlight) await service.spaceAccess.settle();
        const currentHost = await service.projectContext(body.context);
        if (service.spaceAccess.inFlight) await service.spaceAccess.settle();
        const turn = store.row('SELECT id,completedAt FROM turns WHERE sessionId=? AND nativeKey=turn_key(?)', session.id, nativeTurnId);
        const expired = !currentHost || turn?.completedAt;
        if (expired && !deliveries.length) return fail('CONTEXT_MISSING', 'The user turn has ended or changed');
        const submission = insert.run(scope.id, scope.connectionId, id, 'uncertain', new Date().toISOString()).lastInsertRowid;
        let delivery: Delivery;
        if (expired) {
            delivery = { spaceId: id, status: 'skipped', error: 'The current host identity has expired' };
        } else if (contextScope(service, currentHost)?.id !== scope.id || service.spaceAccess.blocked(id) || store.revokedSession(agentType, nativeSessionId) || revision !== config.revision || store.session(session.id)?.objectId !== scope.id || typeof boundAt !== 'string' || bindingTime(id) !== boundAt) {
            delivery = { spaceId: id, status: 'skipped', error: 'Bindings or configuration have changed' };
        } else {
            try {
                project?.assertBindings();
                const receipt = await cloud.call<{ task_id: string }>('add/message', explicitMessageRequest(config.value.uploadUserId, session, id, messages),
                    { scopeId: scope.id, projectId: scope.projectId, agentType, sessionId: session.id, conversationId: turn ? String(turn.id) : null, spaceId: id },
                    { beforeSend: assertCurrentContext });
                delivery = { spaceId: id, status: 'accepted', taskId: receipt.task_id };
            } catch (error) {
                const failure = operationFailure(error, service.error(error));
                if (targets.length === 1) singleFailure = failure;
                delivery = { spaceId: id, status: object(error).uncertain ? 'uncertain' : 'failed',
                    error: failure.error.message, failure: failure.error };
            }
        }
        update.run(delivery.status === 'accepted' ? delivery.taskId : null, delivery.status,
            delivery.status === 'accepted' ? new Date().toISOString() : null, submission);
        deliveries.push(delivery);
    }
    if (singleFailure && isCloudStatus(singleFailure.status))
        return { ...singleFailure, status: singleFailure.status, data:{deliveries} };
    const accepted = deliveries.filter(item => item.status === 'accepted').length;
    const status = accepted === deliveries.length ? 'ACCEPTED' : accepted ? 'PARTIAL'
        : deliveries.some(item => item.status === 'uncertain') ? 'UNCERTAIN' : 'UNAVAILABLE';
    return { ok: status === 'ACCEPTED', status, data: { deliveries },
        error: status === 'ACCEPTED' ? null : { message: 'Acceptance is unconfirmed for some or all targets; check per-Space receipts' } };
}
