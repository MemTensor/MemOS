import { validUploadUserId } from '../config/config.ts';
import { rememberHistoryDownload } from '../storage/history-downloads.ts';
import type { SearchIdentity } from './search-identity.ts';
import type { PluginService } from './service.ts';
import { contextScope, isProjectId, projectAccess } from './memory-access.ts';
import { failure, operationFailure, ReadFailure } from '../cloud/errors.ts';
export { contextScope } from './memory-access.ts';
import { taskStatus } from './task-status.ts';
import { listMemory } from './list.ts';
import { defaultMessageLimit, isPersonalMutation, type PersonalResult } from '../cloud/personal.ts';
import { object } from '../adapters/_shared/transcript.ts';
import { profiles } from '../adapters/registry.ts';
import type { CreationContext } from '../storage/create-contexts.ts';
import { personalSearchContent } from '../recall/format.ts';
export { personalSearchContent } from '../recall/format.ts';

export function personalFailure(status: string, message: string): PersonalResult {
    return { ok: false, status, data: null, error: { message } };
}

export async function readSourceMessages(service: PluginService, input: Record<string, unknown>,
    identity?: CreationContext, mcp = false): Promise<PersonalResult> {
    if (service.spaceAccess.inFlight && !await service.spaceAccess.settle())
        return personalFailure('UNAVAILABLE', 'Cloud connection changed during the request');
    if (identity && (service.store.revokedSession(identity.agentType, identity.nativeSessionId) ||
        service.store.revokedProject(identity.agentType, identity.cwd, identity.nativeSessionId)))
        return personalFailure('NOT_BOUND', 'Project Space access has been revoked');
    const revision = service.config.revision, access = service.spaceAccess.revision;
    const targets = identity && contextScope(service, identity)?.spaceIds;
    if (targets?.some(id => service.spaceAccess.blocked(id)))
        return personalFailure('UNAVAILABLE', 'Space access could not be verified');
    const result = await service.personal.execute('messages', input);
    if (service.spaceAccess.inFlight) await service.spaceAccess.settle();
    if (service.config.revision !== revision || service.spaceAccess.invalidated(access, targets ?? []))
        return personalFailure('UNAVAILABLE', 'Cloud connection changed during the request');
    if (!result.ok) return result;
    const envelope = object(result.data);
    const data = object(envelope.data ?? envelope);
    const rows = data.message_detail_list ?? data.messages ?? data.message_list;
    if (!Array.isArray(rows)) return personalFailure('INVALID_RESPONSE', 'Cloud response lacks source messages');
    if (service.spaceAccess.containsDeniedSpace(data, rows))
        return personalFailure('NOT_BOUND', 'Project Space access has been revoked');
    const response = mcp ? { ok: true, status: 'OK', error: null,
        data: { conversation_id: input.conversation_id, messages: rows.slice(0, Number(input.message_limit_number ?? defaultMessageLimit)) } } : result;
    if (identity) rememberHistoryDownload(service.store.db, identity, response);
    return response;
}

export async function personalMemory(service: PluginService, body: Record<string, unknown>,
    verified?: { identity: CreationContext; budget: SearchIdentity }): Promise<PersonalResult> {
    if (typeof body.command !== 'string' || !body.input || typeof body.input !== 'object' || Array.isArray(body.input)
        || Object.keys(body).some(key => !['command', 'input', 'context'].includes(key)))
        return personalFailure('INVALID_INPUT', 'Provide a valid command and arguments');
    const input = { ...object(body.input) };
    const search = verified?.budget;
    let identity: CreationContext | undefined;
    if ('context' in body) {
        const pending = body.command !== 'space list' && service.spaceAccess.inFlight;
        if (pending && !await (search ? search.wait(() => service.spaceAccess.settle()) : service.spaceAccess.settle()))
            return personalFailure('UNAVAILABLE', 'Cloud connection changed during the request');
        identity = verified && !pending ? verified.identity : await service.projectContext(body.context, search);
        if (!identity) return personalFailure('CONTEXT_MISSING', 'The current host identity has expired');
        if (body.command !== 'space list' && (service.store.revokedSession(identity.agentType, identity.nativeSessionId)
            || (['search','add','list'].includes(body.command) && service.store.revokedProject(identity.agentType, identity.cwd, identity.nativeSessionId))))
            return personalFailure('NOT_BOUND', 'Project Space access has been revoked');
        if (['search', 'add'].includes(body.command) && contextScope(service, identity)?.spaceIds.length)
            return personalFailure('INVALID_INPUT', 'Use the project search or add route for a bound session');
    }
    if (body.command === 'messages') return readSourceMessages(service, input, identity);
    if (body.command === 'list' || body.command === 'show' || body.command === 'status') {
        const scope = identity && contextScope(service, identity);
        const access = scope?.spaceIds.length ? projectAccess(service, scope, () => service.projectContext(body.context)) : undefined;
        try {
            if (body.command === 'status') return await taskStatus(service, input, scope, access?.assertBindings);
            access?.assertBindings();
            if (body.command === 'list') return await listMemory(service, input, scope?.spaceIds ?? [], access?.assertBindings);
            if (identity && typeof input.memory_id === 'string') {
                if (access) return (await access.readOwnedMemory(input.memory_id, input)).result;
                if (isProjectId(input.memory_id)) return personalFailure('NOT_BOUND', 'No usable project Space binding');
            }
        } catch (error) { return operationFailure(error, service.error(error)); }
    }
    if (['add', 'extract', 'feedback', 'chat'].includes(body.command)) {
        const defaults = service.config.value.personalDefaults ?? {};
        if (identity) {
            input.conversation_id = `${identity.agentType}:${identity.nativeSessionId}`;
            input.agent_id = identity.agentType;
        } else {
            const conversation = defaults.conversation_id || (body.command === 'add' ? undefined : 'memos-cli-default');
            if (conversation) input.conversation_id ??= conversation;
            if (defaults.agent_id) input.agent_id ??= defaults.agent_id;
        }
        if (['add', 'feedback', 'chat'].includes(body.command) && defaults.app_id) input.app_id ??= defaults.app_id;
    }
    const revision = service.config.revision;
    const beforeSend = async () => {
        if (!identity) return;
        if (service.spaceAccess.inFlight) await service.spaceAccess.settle();
        const current = await service.projectContext(body.context, search);
        if (!current) throw new ReadFailure(failure('CONTEXT_MISSING', 'The current host identity has expired'));
        if (service.store.revokedSession(current.agentType, current.nativeSessionId)
            || (body.command !== 'feedback' && (service.store.revokedProject(current.agentType, current.cwd, current.nativeSessionId) || contextScope(service, current)?.spaceIds.length)))
            throw new ReadFailure(failure('NOT_BOUND', 'Project bindings changed'));
    };
    const result = body.command === 'space list' && !Object.keys(input).length
        ? await service.spaceAccess.refresh(identity ? async () => !!await service.projectContext(body.context) : undefined) : await service.personal.execute(body.command, input, search ? service.searchCloudBudget(search, beforeSend) : { beforeSend });
    if (identity && !await (search ? search.recheck(() => service.projectContext(body.context, search))
        : service.projectContext(body.context))) {
        const failure = personalFailure(isPersonalMutation(body.command) ? 'UNCERTAIN' : 'CONTEXT_MISSING', 'The user turn changed during the request; check existing receipts');
        if (['add', 'feedback'].includes(body.command)) failure.data = result.data;
        return failure;
    }
    if (body.command === 'space list' && result.ok) {
        if (revision !== service.config.revision)
            return personalFailure('UNAVAILABLE', 'Cloud connection changed during the request');
    }
    if (body.command === 'show' && identity && result.ok) {
        const envelope = object(result.data);
        if (object(envelope.data ?? envelope).space_id !== undefined)
            return personalFailure('NOT_BOUND', 'No usable project Space binding');
    }
    if (body.command === 'search' && result.ok)
        return { ...result, data: { content: personalSearchContent(result.data) } };
    return result;
}


function publicCloudConfig(service: PluginService) {
    const value = service.config.value;
    return { platform: { base_url: value.baseUrl, api_key: value.apiKey ? '[REDACTED]' : '' },
        defaults: { ...value.personalDefaults, user_id: value.uploadUserId } };
}

export async function adminCommand(service: PluginService, body: Record<string, unknown>, hostContext?: unknown): Promise<PersonalResult> {
    const success = (data: unknown): PersonalResult => ({ ok: true, status: 'OK', data, error: null });
    if (typeof body.command !== 'string' || !body.input || typeof body.input !== 'object' || Array.isArray(body.input)
        || Object.keys(body).some(key => !['command', 'input'].includes(key)))
        return personalFailure('INVALID_INPUT', 'Invalid administration arguments');
    const input = object(body.input);
    try {
        if (hostContext !== undefined && !await service.projectContext(hostContext))
            return personalFailure('CONTEXT_MISSING', 'This tool execution context has expired');
        if (body.command === 'init' || body.command === 'uninstall') {
            if (typeof input.agent !== 'string' || Object.keys(input).some(key => key !== 'agent'))
                return personalFailure('INVALID_INPUT', 'Specify the host with --agent');
            const profile = profiles.find(item => item.id === input.agent || item.command === input.agent);
            if (!profile) return personalFailure('INVALID_INPUT', 'Unsupported host');
            const connection = body.command === 'init' ? await service.personal.probe() : null;
            if (hostContext !== undefined && !await service.projectContext(hostContext))
                return personalFailure('CONTEXT_MISSING', 'This tool execution context has expired');
            if (connection && !connection.ok) return connection;
            return success({ installation: await service.changeAdapter(profile.id, body.command === 'uninstall'), ...(connection ? { connection } : {}) });
        }
        const configuration = publicCloudConfig(service);
        if (body.command === 'config show') {
            if (Object.keys(input).length) return personalFailure('INVALID_INPUT', 'config show does not accept arguments');
            return success(configuration);
        }
        if (typeof input.key !== 'string' || Object.keys(input).some(key => !['key', 'value'].includes(key)))
            return personalFailure('INVALID_INPUT', 'Provide a configuration key');
        const [section, key, extra] = input.key.split('.');
        const defaults = ['user_id', 'conversation_id', 'framework', 'agent_id', 'app_id', 'run_id', 'multi_view_enabled'];
        const supported = !extra && (section === 'platform' && ['api_key', 'base_url'].includes(key!)
            || section === 'defaults' && defaults.includes(key!));
        if (!supported) return personalFailure('INVALID_INPUT', 'Unknown configuration key: ' + input.key);
        if (body.command === 'config get') return success({ key: input.key, value: object(object(configuration)[section!])[key!] ?? null });
        if (body.command !== 'config set' || !Object.hasOwn(input, 'value')) return personalFailure('INVALID_INPUT', 'Provide a configuration value');
        if (section === 'defaults') {
            if (key === 'user_id') {
                if (!validUploadUserId(input.value)) return personalFailure('INVALID_INPUT', 'Use 1–20 letters (A–Z, a–z), digits, hyphens or underscores for user_id');
                service.configure({ uploadUserId: input.value });
            } else {
                let value: unknown = input.value;
                if (key === 'multi_view_enabled') {
                    if (typeof value === 'string' && ['true', 'false'].includes(value)) value = value === 'true';
                    if (typeof value !== 'boolean') return personalFailure('INVALID_INPUT', 'The configuration value must be true or false');
                } else if (typeof value !== 'string') return personalFailure('INVALID_INPUT', 'The configuration value must be a string');
                service.configure({ personalDefaults: { ...service.config.value.personalDefaults, [key!]: value } });
            }
        } else {
            if (typeof input.value !== 'string') return personalFailure('INVALID_INPUT', 'The configuration value must be a string');
            service.configure(key === 'api_key' ? { apiKey: input.value } : { baseUrl: input.value });
        }
        return success({ key: input.key, value: object(object(publicCloudConfig(service))[section!])[key!] ?? null });
    } catch (error) { return personalFailure('UNAVAILABLE', service.error(error)); }
}
