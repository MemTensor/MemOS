import type { PluginService } from './service.ts';
import { listMemory } from './list.ts';
import { isPersonalMutation, type PersonalResult } from '../cloud/personal.ts';
import { object } from '../adapters/_shared/transcript.ts';
import { profiles } from '../adapters/registry.ts';
import type { CreationContext } from '../storage/create-contexts.ts';
import { personalSearchContent } from '../recall/format.ts';
export { personalSearchContent } from '../recall/format.ts';

export function personalFailure(status: string, message: string): PersonalResult {
    return { ok: false, status, data: null, error: { message } };
}

export function contextScope(service: PluginService, identity: CreationContext) {
    const known = service.store.row('SELECT objectId FROM sessions WHERE agentType=? AND nativeSessionId=?', identity.agentType, identity.nativeSessionId);
    return known ? service.store.memory.get(String(known.objectId)) : service.store.memory.resolve(identity.agentType, identity.cwd, false);
}

export async function personalMemory(service: PluginService, body: Record<string, unknown>): Promise<PersonalResult> {
    if (typeof body.command !== 'string' || !body.input || typeof body.input !== 'object' || Array.isArray(body.input)
        || Object.keys(body).some(key => !['command', 'input', 'context'].includes(key)))
        return personalFailure('INVALID_INPUT', 'Provide a valid command and arguments');
    const input = { ...object(body.input) };
    let identity: CreationContext | undefined;
    if ('context' in body) {
        identity = await service.projectContext(body.context);
        if (!identity) return personalFailure('CONTEXT_MISSING', 'The current host identity has expired');
        if (['search', 'add'].includes(body.command) && contextScope(service, identity)?.spaceIds.length)
            return personalFailure('INVALID_INPUT', 'Use the project search or add route for a bound session');
    }
    if (body.command === 'list') {
        // An accepted read finishes against its initial bindings, even if the host advances meanwhile.
        const spaceIds = [...(identity ? contextScope(service, identity)?.spaceIds ?? [] : [])];
        return listMemory(service, input, spaceIds);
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
    const result = await service.personal.execute(body.command, input);
    if (identity && !await service.projectContext(body.context)) {
        const failure = personalFailure(isPersonalMutation(body.command) ? 'UNCERTAIN' : 'CONTEXT_MISSING', 'The user turn changed during the request; check existing receipts');
        if (['add', 'feedback'].includes(body.command)) failure.data = result.data;
        return failure;
    }
    if (body.command === 'search' && result.ok)
        return { ...result, data: { content: personalSearchContent(result.data) } };
    return result;
}


function publicCloudConfig(service: PluginService) {
    const value = service.config.value;
    return { platform: { base_url: value.baseUrl, api_key: value.apiKey ? '[REDACTED]' : '' },
        defaults: { ...value.personalDefaults, user_id: 'memos-cli' } };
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
                if (input.value !== 'memos-cli') return personalFailure('INVALID_INPUT', 'user_id is fixed to memos-cli');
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
