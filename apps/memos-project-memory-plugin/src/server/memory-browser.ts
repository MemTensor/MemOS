import { accountSpaceList } from '../cloud/personal.ts';
import { invalidResponse, verifyPage } from './memory-access.ts';
import { profiles } from '../adapters/registry.ts';
import { object } from '../adapters/_shared/transcript.ts';
import type { PluginService } from './service.ts';

export async function memorySpaces(service: PluginService) {
    const result = await service.listSpaces({ scope: 'account' });
    if (!result.ok) throw new Error(result.error?.message ?? 'Failed to read cloud Spaces');
    const list = accountSpaceList(result.data);
    if (!list) throw new Error('MemOS list/space response lacks the Space list');
    return { list: list.filter(row => !service.spaceAccess.blocked(String(object(row).space_id))) };
}

function currentBindings(service: PluginService) {
    return service.store.rows(`SELECT DISTINCT b.spaceId, a.agentType, p.id AS projectId, p.name, p.root
        FROM bindings b JOIN project_agents a ON a.id=b.objectId JOIN projects p ON p.id=a.projectId
        WHERE b.connectionId=? AND b.spaceId IS NOT NULL AND NOT space_suspended(b.spaceId)
        AND (a.agentType<>'codex-cli' OR p.id LIKE 'codex-project:%') ORDER BY p.root, p.id, a.agentType`, service.store.connectionId());
}

export function memoryFilters(service: PluginService) {
    const agents = new Set<string>();
    const projects = new Map<string, { id: string; name: string; root: string; agent_types: string[] }>();
    const spaceBindings = [];
    for (const row of currentBindings(service)) {
        const id = String(row.projectId), agent = String(row.agentType);
        agents.add(agent);
        const project = projects.get(id) ?? { id, name: String(row.name), root: String(row.root), agent_types: [] };
        if (!project.agent_types.includes(agent)) project.agent_types.push(agent);
        projects.set(id, project);
        spaceBindings.push({ space_id: String(row.spaceId), project_id: id, agent_type: agent });
    }
    const agentNames = Object.fromEntries(profiles.filter(profile => agents.has(profile.id)).map(profile => [profile.id, profile.name]));
    return { agents: [...agents].sort(), agent_names: agentNames, projects: [...projects.values()], space_bindings: spaceBindings };
}

function dateSelector(params: URLSearchParams) {
    const from = params.get('from'), to = params.get('to');
    if (from === null && to === null) return {};
    const boundary = (day: string, nextDay: boolean) => {
        const midnight = Date.parse(day + 'T00:00:00Z');
        if (!/^\d{4}-\d{2}-\d{2}$/.test(day) || !Number.isFinite(midnight) || new Date(midnight).toISOString().slice(0, 10) !== day)
            throw new Error('Choose a valid calendar date (YYYY-MM-DD)');
        // Shanghai midnight is the previous UTC day at 16:00. The cloud accepts a UTC timestamp without an offset.
        const utc = midnight - 8 * 3_600_000 + (nextDay ? 86_400_000 : 0);
        return new Date(utc).toISOString().slice(0, 19).replace('T', ' ');
    };
    const range = { ...(from === null ? {} : { gte: boundary(from, false) }), ...(to === null ? {} : { lt: boundary(to, true) }) };
    if (from !== null && to !== null && from > to) throw new Error('Start date must be on or before the end date');
    return { filter: { and: [{ update_time: range }] } };
}

export async function readPage(service: PluginService, selector: Record<string, unknown>, page: number, size: number,
    spaceId = typeof selector.space_id === 'string' ? selector.space_id : undefined): Promise<Record<string, unknown> & { total: number }> {
    const revision = service.spaceAccess.revision, config = service.config.revision;
    if (service.spaceAccess.inFlight && !await service.spaceAccess.settle())
        throw new Error('Cloud connection configuration changed; refresh the memory list');
    if (spaceId && service.spaceAccess.blocked(spaceId))
        throw new Error('Space access has been revoked');
    const data = await service.cloud.call('get/memory', { ...selector, page, size });
    if (service.spaceAccess.inFlight) await service.spaceAccess.settle();
    if (config !== service.config.revision) throw new Error('Cloud connection configuration changed; refresh the memory list');
    const rows = data.entry_detail_list ?? data.topic_detail_list;
    if (service.spaceAccess.invalidated(revision, spaceId ? [spaceId] : []) || service.spaceAccess.containsDeniedSpace(data, Array.isArray(rows) ? rows : []))
        throw new Error('Space access changed; refresh the memory list');
    const total = data.total;
    if (typeof total !== 'number' || !Number.isSafeInteger(total) || total < 0) invalidResponse('MemOS get/memory returned an invalid total');
    // Some project responses include only total and the list.
    return { ...data, total, current: data.current ?? page, size: data.size ?? size, pages: data.pages ?? Math.ceil(total / size) };
}

async function accountTopics(service: PluginService, page: number, size: number, params: URLSearchParams) {
    const dates = dateSelector(params);
    const agent = params.get('agent'), project = params.get('project');
    const spaceId = params.get('space_id')?.trim();
    if (spaceId === '') throw new Error('Select a Space');
    const matches = (binding: { agentType?: unknown; projectId?: unknown }) =>
        (!agent || binding.agentType === agent) && (!project || binding.projectId === project);
    if (spaceId) {
        if ((agent || project) && !currentBindings(service).some(row => row.spaceId === spaceId && matches(row)))
            return { topic_detail_list: [], total: 0, current: page, size, pages: 0 };
        const data = await readPage(service, { space_id: spaceId, ...dates }, page, size);
        verifyPage(data.topic_detail_list, spaceId);
        return data;
    }
    const revision = service.config.revision;
    if (service.spaceAccess.inFlight) await service.spaceAccess.settle();
    // Pagination uses the last synchronized inventory. It never starts an independent list request.
    const list = service.spaceAccess.currentSpaces();
    if (revision !== service.config.revision) throw new Error('Cloud connection configuration changed; refresh the memory list');
    if (!list) throw new Error('Refresh the account Space list to verify access');
    const access = service.spaceAccess.revision;
    const spaces = new Map<string, string>();
    for (const item of list) {
        const { space_id, space_name } = object(item);
        if (typeof space_id !== 'string' || !space_id.trim()) throw new Error('Cloud Space list lacks a Space ID');
        spaces.set(space_id, typeof space_name === 'string' ? space_name : '');
    }

    const roots = new Map<string, Set<string>>();
    const matchingSpaces = new Set<string>();
    for (const binding of currentBindings(service)) {
        const id = String(binding.spaceId);
        if (!roots.has(id)) roots.set(id, new Set());
        roots.get(id)!.add(String(binding.root));
        if (matches(binding)) matchingSpaces.add(id);
    }
    if (agent || project) {
        for (const id of spaces.keys()) if (!matchingSpaces.has(id)) spaces.delete(id);
    }

    const data = await topicPage(service, [...spaces.keys()], page, size, dates);
    if (revision !== service.config.revision || service.spaceAccess.invalidated(access, [...spaces.keys()]))
        throw new Error('Space access changed; refresh the memory list');
    return { ...data, topic_detail_list: data.topic_detail_list.map(topic => ({
        ...topic, space_name: spaces.get(topic.space_id), project_roots: [...(roots.get(topic.space_id) ?? [])],
    })) };
}

export async function spaceTopicPage(service: PluginService, spaceId: string, page: number, size: number,
    check: () => void, selector: Record<string, unknown> = {}) {
    const data = await readPage(service, { space_id: spaceId, ...selector }, page, size);
    check();
    const topics = verifyPage(data.topic_detail_list, spaceId);
    return { total: data.total, current: data.current, size: data.size, pages: data.pages,
        topic_detail_list: topics.map(topic => ({ ...topic, space_id: spaceId })) };
}

export async function topicPage(service: PluginService, spaceIds: string[], page: number, size: number,
    selector: Record<string, unknown> = {}, assertBindings?: () => void) {
    const revision = service.config.revision;
    const rows = [];
    const offset = (page - 1) * size;
    let total = 0;
    // Stable space order lets us skip non-overlapping pages. Sequential reads occupy at most one cloud slot.
    for (const spaceId of [...new Set(spaceIds)].sort()) {
        const fetchPage = (number: number) => spaceTopicPage(service, spaceId, number, size, () => {
            assertBindings?.();
            if (revision !== service.config.revision) throw new Error('Cloud connection configuration changed; refresh the memory list');
        }, selector);
        const first = await fetchPage(1);
        const from = Math.max(0, offset - total), to = Math.min(first.total, offset + size - total);
        total += first.total;
        if (from >= to) continue;
        for (let number = Math.floor(from / size) + 1; number <= Math.ceil(to / size); number++) {
            const data = number === 1 ? first : await fetchPage(number);
            const base = (number - 1) * size;
            if (data.total !== first.total || data.topic_detail_list.length !== Math.min(size, first.total - base))
                throw new Error('The cloud Topic list changed; refresh before retrying');
            rows.push(...data.topic_detail_list.slice(Math.max(0, from - base), to - base));
        }
    }
    return { topic_detail_list: rows, total, current: page, size, pages: Math.ceil(total / size) };
}

export async function memoryPage(service: PluginService, params: URLSearchParams, view: 'topics' | 'entries') {
    const page = Number(params.get('page') ?? '1'), size = Number(params.get('size') ?? '10');
    if (!Number.isSafeInteger(page) || page < 1 || !Number.isSafeInteger(size) || size < 1 || size > 50)
        throw new Error('Page must be a positive integer and page size must be an integer from 1 to 50');

    if (view === 'topics') return accountTopics(service, page, size, params);
    const topicId = params.get('topic_id')?.trim(), type = params.get('type');
    if (!topicId) throw new Error('Select a Topic');
    if (type !== 'decision' && type !== 'experience' && type !== 'timeline') throw new Error('Select a valid record category');
    const spaceId = params.get('space_id')?.trim();
    const result = await readPage(service, { topic_id: topicId, type }, page, size, spaceId);
    if (spaceId && typeof result.space_id === 'string' && result.space_id !== spaceId)
        invalidResponse('Topic does not belong to the requested Space');
    return result;
}
