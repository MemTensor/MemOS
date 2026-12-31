import type { PluginService } from './service.ts';
import type { PersonalResult } from '../cloud/personal.ts';
import { verifyPage, readDetail } from './memory-access.ts';
import { operationFailure } from '../cloud/errors.ts';
import { readPage, topicPage } from './memory-browser.ts';

export async function entryPage(service: PluginService, spaceIds: string[], topicId: string, type: string,
    page: number, size: number, assertBindings: () => void) {
    const { value } = await readDetail(service, topicId, spaceIds, assertBindings);
    const data = await readPage(service, { topic_id: topicId, type }, page, size, String(value.space_id));
    assertBindings();
    const spaceId = String(value.space_id);
    const rows = verifyPage(data.entry_detail_list, spaceId, topicId);
    return { data, spaceId, rows };
}

export async function listMemory(service: PluginService, input: Record<string, unknown>, spaceIds: string[], assertBindings?: () => void): Promise<PersonalResult> {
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
        if (topic_id !== undefined) return fail('NOT_BOUND', 'No usable project Space binding');
        return service.personal.execute('list', input);
    }
    if ('include_preference' in input || 'include_tool_memory' in input)
        return fail('INVALID_INPUT', 'Preference and tool-memory options apply only to personal-memory lists');
    if (!assertBindings) return fail('NOT_BOUND', 'No usable project Space binding');
    try {
        const data = typeof topic_id === 'string'
            ? (await entryPage(service, spaceIds, topic_id, String(type), Number(page), Number(size), assertBindings)).data
            : await topicPage(service, spaceIds, Number(page), Number(size), {}, assertBindings);
        return { ok:true, status:'SUCCESS', data, error:null };
    } catch (error) {
        return operationFailure(error, service.error(error));
    }
}
