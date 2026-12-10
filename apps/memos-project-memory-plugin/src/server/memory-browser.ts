import { object } from '../adapters/_shared/transcript.ts';
import type { PluginService } from './service.ts';

export async function memorySpaces(service: PluginService) {
    const result = await service.personal.execute('space list', {});
    if (!result.ok) throw new Error(result.error?.message ?? 'Failed to read cloud Spaces');
    const payload = object(result.data).data;
    const list = Array.isArray(payload) ? payload : object(payload).list;
    if (!Array.isArray(list)) throw new Error('MemOS list/space response lacks the Space list');
    return { list };
}

async function readPage(service: PluginService, selector: Record<string, string>, page: number, size: number): Promise<Record<string, unknown> & { total: number }> {
    const data = await service.cloud.call('get/memory', { ...selector, page, size });
    const total = data.total;
    if (typeof total !== 'number' || !Number.isSafeInteger(total) || total < 0) throw new Error('MemOS get/memory returned an invalid total');
    // Some project responses include only total and the list.
    return { ...data, total, current: data.current ?? page, size: data.size ?? size, pages: data.pages ?? Math.ceil(total / size) };
}

async function accountTopics(service: PluginService, page: number, size: number) {
    const revision = service.config.revision;
    const checkConnection = () => {
        if (revision !== service.config.revision) throw new Error('Cloud connection configuration changed; refresh the memory list');
    };
    const { list } = await memorySpaces(service);
    checkConnection();
    const spaces = new Map<string, string>();
    for (const item of list) {
        const { space_id, space_name } = object(item);
        if (typeof space_id !== 'string' || !space_id.trim()) throw new Error('Cloud Space list lacks a Space ID');
        spaces.set(space_id, typeof space_name === 'string' ? space_name : '');
    }

    const roots = new Map<string, string[]>();
    const bindings = service.store.rows(`SELECT DISTINCT b.spaceId, p.root FROM bindings b
        JOIN project_agents a ON a.id=b.objectId JOIN projects p ON p.id=a.projectId
        WHERE b.connectionId=? AND b.spaceId IS NOT NULL ORDER BY p.root`, service.store.connectionId());
    for (const binding of bindings) {
        const id = String(binding.spaceId);
        if (!roots.has(id)) roots.set(id, []);
        roots.get(id)!.push(String(binding.root));
    }

    const rows = [];
    const offset = (page - 1) * size;
    let total = 0;
    // Stable space order lets us skip non-overlapping pages. Sequential reads occupy at most one cloud slot.
    for (const spaceId of [...spaces.keys()].sort()) {
        const fetchPage = async (number: number) => {
            const data = await readPage(service, { space_id: spaceId }, number, size);
            checkConnection();
            return { total: data.total, topics: data.topic_detail_list as Record<string, unknown>[] };
        };
        const first = await fetchPage(1);
        const from = Math.max(0, offset - total), to = Math.min(first.total, offset + size - total);
        total += first.total;
        if (from >= to) continue;
        for (let number = Math.floor(from / size) + 1; number <= Math.ceil(to / size); number++) {
            const data = number === 1 ? first : await fetchPage(number);
            const base = (number - 1) * size;
            if (data.total !== first.total || data.topics.length !== Math.min(size, first.total - base))
                throw new Error('The cloud Topic list changed; refresh before retrying');
            for (const topic of data.topics.slice(Math.max(0, from - base), to - base)) {
                rows.push({ ...topic, space_id: spaceId, space_name: spaces.get(spaceId), project_roots: roots.get(spaceId) ?? [] });
            }
        }
    }
    return { topic_detail_list: rows, total, current: page, size, pages: Math.ceil(total / size) };
}

export async function memoryPage(service: PluginService, params: URLSearchParams, view: 'topics' | 'entries') {
    const page = Number(params.get('page') ?? '1'), size = Number(params.get('size') ?? '10');
    if (!Number.isSafeInteger(page) || page < 1 || !Number.isSafeInteger(size) || size < 1 || size > 50)
        throw new Error('Page must be a positive integer and page size must be an integer from 1 to 50');

    if (view === 'topics') {
        if (!params.has('space_id')) return accountTopics(service, page, size);
        const spaceId = params.get('space_id')?.trim();
        if (!spaceId) throw new Error('Select a Space');
        return readPage(service, { space_id: spaceId }, page, size);
    }
    const topicId = params.get('topic_id')?.trim(), type = params.get('type');
    if (!topicId) throw new Error('Select a Topic');
    if (type !== 'decision' && type !== 'experience' && type !== 'timeline') throw new Error('Select a valid record category');
    return readPage(service, { topic_id: topicId, type }, page, size);
}
