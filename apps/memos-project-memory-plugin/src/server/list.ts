import type { PluginService } from './service.ts';
import type { PersonalResult } from '../cloud/personal.ts';
import { object } from '../adapters/_shared/transcript.ts';
import { readPage, topicPage } from './memory-browser.ts';

export async function listMemory(service: PluginService, input: Record<string, unknown>, spaceIds: string[]): Promise<PersonalResult> {
    const fail = (status: string, message: string): PersonalResult => ({ ok: false, status, data: null, error: { message } });
    const { topic_id, type, page = 1, size = 10 } = input;
    if (Object.keys(input).some(key => !['topic_id', 'type', 'page', 'size', 'include_preference', 'include_tool_memory'].includes(key)))
        return fail('INVALID_INPUT', 'Unsupported list argument');
    if (!Number.isSafeInteger(page) || Number(page) < 1 || !Number.isSafeInteger(size) || Number(size) < 1 || Number(size) > 50)
        return fail('INVALID_INPUT', 'Page must be a positive integer and page size must be an integer from 1 to 50');
    if ((topic_id === undefined) !== (type === undefined))
        return fail('INVALID_INPUT', '--topic-id and --type must be supplied together');
    if (topic_id !== undefined && (typeof topic_id !== 'string' || !topic_id.trim() || typeof type !== 'string' || !['decision', 'experience', 'timeline'].includes(type)))
        return fail('INVALID_INPUT', 'Provide a Topic ID and type decision, experience or timeline');
    if (!spaceIds.length) {
        if (topic_id !== undefined) return fail('INVALID_INPUT', 'Topic browsing requires a bound project');
        return service.personal.execute('list', input);
    }
    if ('include_preference' in input || 'include_tool_memory' in input)
        return fail('INVALID_INPUT', 'Preference and tool-memory options apply only to personal-memory lists');
    const revision = service.config.revision;
    try {
        if (typeof topic_id === 'string') {
            const detail = await service.personal.execute('show', { memory_id: topic_id });
            if (!detail.ok) return { ...detail, data: null };
            const topic = object(object(detail.data).data);
            if (topic.id !== topic_id || typeof topic.space_id !== 'string')
                return fail('UNAVAILABLE', 'Cloud Topic response lacks a matching ID and Space ID');
            if (!spaceIds.includes(topic.space_id))
                return fail('INVALID_INPUT', 'Topic is not in the current project bindings');
            if (revision !== service.config.revision) throw new Error('Cloud connection configuration changed; refresh the memory list');
        }
        const data = typeof topic_id === 'string'
            ? await readPage(service, { topic_id, type }, Number(page), Number(size))
            : await topicPage(service, spaceIds, Number(page), Number(size));
        if (revision !== service.config.revision) throw new Error('Cloud connection configuration changed; refresh the memory list');
        return { ok: true, status: 'SUCCESS', data, error: null };
    } catch (error) {
        return fail('UNAVAILABLE', service.error(error));
    }
}
