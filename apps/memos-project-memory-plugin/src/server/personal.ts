import type { PluginService } from './service.ts';
import type { PersonalResult } from '../cloud/personal.ts';
import { object } from '../adapters/_shared/transcript.ts';
import { profiles } from '../adapters/registry.ts';
import type { CreationContext } from '../storage/create-contexts.ts';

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
        return personalFailure('INVALID_INPUT', '请提供有效的命令和参数');
    const input = { ...object(body.input) };
    let identity: CreationContext | undefined;
    if ('context' in body) {
        identity = await service.projectContext(body.context);
        if (!identity) return personalFailure('CONTEXT_MISSING', '当前宿主身份已失效');
        if (['search', 'add', 'list'].includes(body.command) && contextScope(service, identity)?.spaceIds.length)
            return personalFailure('PROJECT_PENDING', '当前会话已绑定项目，请使用项目入口；项目浏览扩展稍后接入');
    }
    if (['search', 'add', 'extract', 'feedback', 'chat'].includes(body.command)) {
        const defaults = service.config.value.personalDefaults ?? {};
        if (identity) {
            input.conversation_id = `${identity.agentType}:${identity.nativeSessionId}`;
            input.agent_id = identity.agentType;
        } else {
            input.conversation_id ??= defaults.conversation_id || 'memos-cli-default';
            if (defaults.agent_id) input.agent_id ??= defaults.agent_id;
        }
        if (['add', 'feedback', 'chat'].includes(body.command) && defaults.app_id) input.app_id ??= defaults.app_id;
    }
    const result = await service.personal.execute(body.command, input);
    if (identity && !await service.projectContext(body.context)) {
        const failure = personalFailure(['add', 'feedback'].includes(body.command) ? 'UNCERTAIN' : 'CONTEXT_MISSING', '请求期间用户轮已变更，请核对已有回执');
        if (['add', 'feedback'].includes(body.command)) failure.data = result.data;
        return failure;
    }
    if (body.command === 'search' && result.ok)
        return { ...result, data: { content: personalSearchContent(result.data) } };
    return result;
}

export function personalSearchContent(response: unknown): string {
    const envelope = object(response), data = object(envelope.data ?? response);
    const lists = ['memory_detail_list', 'preference_detail_list', 'tool_memory_detail_list', 'skill_detail_list'];
    const entries = Array.isArray(envelope.results) ? envelope.results : Array.isArray(envelope.data) ? envelope.data
        : lists.flatMap(key => Array.isArray(data[key]) ? data[key] : []);
    if (entries.length) return entries.map(value => {
        const entry = object(value);
        const content = typeof value === 'string' ? value
            : [entry.content, entry.memory, entry.text, entry.memory_value, entry.preference, entry.tool_value, entry.experience]
                .find(text => typeof text === 'string' && text.trim());
        return typeof content === 'string' && content.trim() ? content : '';
    }).filter(Boolean).join('\n\n');
    if (typeof data.content === 'string' && data.content.trim()) return data.content;
    return '';
}

function publicCloudConfig(service: PluginService) {
    const value = service.config.value;
    return { platform: { base_url: value.personalBaseUrl, api_key: value.apiKey ? '[REDACTED]' : '' },
        project: { base_url: value.baseUrl }, defaults: { ...value.personalDefaults, user_id: 'memos-cli' } };
}

export async function adminCommand(service: PluginService, body: Record<string, unknown>): Promise<PersonalResult> {
    const success = (data: unknown): PersonalResult => ({ ok: true, status: 'OK', data, error: null });
    if (typeof body.command !== 'string' || !body.input || typeof body.input !== 'object' || Array.isArray(body.input)
        || Object.keys(body).some(key => !['command', 'input'].includes(key)))
        return personalFailure('INVALID_INPUT', '管理命令参数无效');
    const input = object(body.input);
    try {
        if (body.command === 'init' || body.command === 'uninstall') {
            if (typeof input.agent !== 'string' || Object.keys(input).some(key => key !== 'agent'))
                return personalFailure('INVALID_INPUT', '请用 --agent 指定宿主');
            const profile = profiles.find(item => item.id === input.agent || item.command === input.agent);
            if (!profile) return personalFailure('INVALID_INPUT', '不支持的宿主');
            const connection = body.command === 'init' ? await service.personal.probe() : null;
            if (connection && !connection.ok) return connection;
            return success({ installation: await service.changeAdapter(profile.id, body.command === 'uninstall'), ...(connection ? { connection } : {}) });
        }
        const configuration = publicCloudConfig(service);
        if (body.command === 'config show') {
            if (Object.keys(input).length) return personalFailure('INVALID_INPUT', 'config show 不接受参数');
            return success(configuration);
        }
        if (typeof input.key !== 'string' || Object.keys(input).some(key => !['key', 'value'].includes(key)))
            return personalFailure('INVALID_INPUT', '请提供配置项名');
        const [section, key, extra] = input.key.split('.');
        const defaults = ['user_id', 'conversation_id', 'framework', 'agent_id', 'app_id', 'run_id', 'multi_view_enabled'];
        const supported = !extra && (section === 'platform' && ['api_key', 'base_url'].includes(key!)
            || section === 'project' && key === 'base_url' || section === 'defaults' && defaults.includes(key!));
        if (!supported) return personalFailure('INVALID_INPUT', '未知配置项：' + input.key);
        if (body.command === 'config get') return success({ key: input.key, value: object(object(configuration)[section!])[key!] ?? null });
        if (body.command !== 'config set' || !Object.hasOwn(input, 'value')) return personalFailure('INVALID_INPUT', '请提供配置值');
        if (section === 'defaults') {
            if (key === 'user_id') {
                if (input.value !== 'memos-cli') return personalFailure('INVALID_INPUT', 'user_id 固定为 memos-cli');
            } else {
                let value: unknown = input.value;
                if (key === 'multi_view_enabled') {
                    if (typeof value === 'string' && ['true', 'false'].includes(value)) value = value === 'true';
                    if (typeof value !== 'boolean') return personalFailure('INVALID_INPUT', '配置值须为 true 或 false');
                } else if (typeof value !== 'string') return personalFailure('INVALID_INPUT', '配置值须为字符串');
                service.configure({ personalDefaults: { ...service.config.value.personalDefaults, [key!]: value } });
            }
        } else {
            if (typeof input.value !== 'string') return personalFailure('INVALID_INPUT', '配置值须为字符串');
            service.configure(section === 'project' ? { baseUrl: input.value } : key === 'api_key' ? { apiKey: input.value } : { personalBaseUrl: input.value });
        }
        return success({ key: input.key, value: object(object(publicCloudConfig(service))[section!])[key!] ?? null });
    } catch (error) { return personalFailure('UNAVAILABLE', service.error(error)); }
}
