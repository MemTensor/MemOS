import { createHash } from 'node:crypto';
import { accountSpaceList, type PersonalResult } from '../cloud/personal.ts';
import { failure, operationFailure, ReadFailure } from '../cloud/errors.ts';
import { invalidResponse, verifyPage } from './memory-access.ts';
import { profiles } from '../adapters/registry.ts';
import { object } from '../adapters/_shared/transcript.ts';
import type { PluginService } from './service.ts';
import { completeSpaceList } from './space-access.ts';

export async function memorySpaces(service: PluginService) {
    const result = await service.listSpaces({ scope: 'account' });
    if (!result.ok) throw new Error(result.error?.message ?? 'Failed to read cloud Spaces');
    const list = accountSpaceList(result.data);
    if (!list) throw new Error('MemOS list/space response lacks the Space list');
    return { list: list.filter(row => !service.spaceAccess.blocked(String(object(row).space_id))) };
}

function observedUserIds(topics: Record<string, unknown>[]) {
    const ids = new Set<string>();
    for (const topic of topics) {
        const entries = [topic, ...[topic.decisions, topic.experiences, topic.timeline].flatMap(value =>
            Array.isArray(value) ? value.map(object) : [])];
        for (const entry of entries) {
            const values = Array.isArray(entry.user_ids) ? entry.user_ids : [entry.user_id];
            for (const value of values) if (typeof value === 'string' && value.trim()) ids.add(value);
        }
    }
    return [...ids].sort();
}

export async function readSpaceInventory(service: PluginService) {
    // A preview reads the account inventory without reconciling local bindings.
    const inventory = await service.personal.execute('space list', {});
    if (!inventory.ok) throw new ReadFailure({ ...failure(inventory.status, 'Space inventory is unavailable'),
        error: inventory.error ?? { message: 'Space inventory is unavailable' } });
    const denied = new Map<string, string>();
    const spaces = completeSpaceList(inventory.data, denied);
    if (!spaces) invalidResponse('The available Space list is incomplete');
    return { spaces, denied };
}

export async function readSpaceOverview(service: PluginService, spaceId: string, name: string, revision: number, limit = 10, signal?: AbortSignal) {
    const accessRevision = service.spaceAccess.revision;
    const check = () => {
        if (revision !== service.config.revision)
            throw new ReadFailure(failure('UNAVAILABLE', 'Cloud connection changed during the request'));
        if (service.spaceAccess.invalidated(accessRevision, [spaceId]))
            throw new ReadFailure(failure('FORBIDDEN', 'Space access changed during the request'));
    };
    check();
    const [metadata, preview] = await Promise.all([
        service.cloud.call('get/space', { space_id: spaceId }, {}, { signal }),
        spaceTopicPage(service, spaceId, 1, limit, check, { signal }),
    ]);
    check();
    const topics: Record<string, unknown>[] = preview.topic_detail_list;
    return {
        spaceId,
        name: typeof metadata.space_name === 'string' ? metadata.space_name : name,
        instructions: typeof metadata.instructions === 'string' ? metadata.instructions : '',
        topicCount: preview.total,
        topics: topics.map(topic => ({
            id: topic.id,
            name: typeof topic.topic_name === 'string' ? topic.topic_name : '',
            updatedAt: typeof topic.update_time === 'string' ? topic.update_time : null,
            summary: typeof topic.topic_summary === 'string' ? topic.topic_summary : '',
        })),
        observedUserIds: observedUserIds(topics),
        boundOnThisDevice: currentBindings(service).some(binding => binding.spaceId === spaceId),
    };
}

export async function showSpace(service: PluginService, input: Record<string, unknown>, hostContext?: unknown): Promise<PersonalResult> {
    if (!input || typeof input !== 'object' || Object.keys(input).some(key => key !== 'target')
        || typeof input.target !== 'string' || !input.target.trim())
        return failure('INVALID_INPUT', 'Provide a Space ID or exact name');
    const target = input.target.trim();
    const revision = service.config.revision;
    if (hostContext !== undefined && !await service.projectContext(hostContext))
        return failure('CONTEXT_MISSING', 'The originating user turn is unavailable');
    try {
        const { spaces, denied } = await readSpaceInventory(service);
        if (hostContext !== undefined && !await service.projectContext(hostContext))
            return failure('CONTEXT_MISSING', 'The originating user turn is unavailable');
        if (revision !== service.config.revision)
            return failure('UNAVAILABLE', 'Cloud connection changed during the request');
        if (denied.has(target) || spaces.has(target) && service.spaceAccess.blocked(target))
            return failure('FORBIDDEN', 'The Space is not accessible with the current cloud connection');
        const candidates = [...spaces].filter(([id, name]) => !service.spaceAccess.blocked(id)
            && (spaces.has(target) ? id === target : name === target)).map(([spaceId, name]) => ({ spaceId, name }));
        if (!candidates.length) return failure('NOT_FOUND', 'No accessible Space matches the ID or exact name');
        if (candidates.length > 1) return { ok: true, status: 'AMBIGUOUS', data: { candidates }, error: null };

        const { spaceId, name } = candidates[0]!;
        const accessRevision = service.spaceAccess.revision;
        const overview = await readSpaceOverview(service, spaceId, name, revision);
        const project = hostContext === undefined ? undefined : await service.projectSpacesDialog({ context: hostContext });
        if (project && !project.ok) return { ...project, data: null };
        if (revision !== service.config.revision) return failure('UNAVAILABLE', 'Cloud connection changed during the request');
        if (service.spaceAccess.invalidated(accessRevision, [spaceId]))
            return failure('FORBIDDEN', 'Space access changed during the request');
        return { ok: true, status: 'FOUND', data: { ...overview,
            boundToCurrentProject: project?.data ? project.data.spaces.some(space => space.spaceId === spaceId) : null,
        }, error: null };
    } catch (error) {
        return operationFailure(error, service.error(error));
    }
}

function currentBindings(service: PluginService) {
    return service.store.rows(`SELECT DISTINCT b.spaceId, b.boundAt, a.agentType, p.id AS projectId, p.name, p.root
        FROM bindings b JOIN project_agents a ON a.id=b.objectId JOIN projects p ON p.id=a.projectId
        WHERE b.connectionId=? AND b.spaceId IS NOT NULL AND NOT space_suspended(b.spaceId)
        AND (a.agentType<>'codex-cli' OR p.id LIKE 'codex-project:%') AND (a.agentType<>'antigravity-app' OR p.id LIKE 'antigravity-project:%') ORDER BY p.root, p.id, a.agentType, b.spaceId`, service.store.connectionId());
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
    spaceId = typeof selector.space_id === 'string' ? selector.space_id : undefined, signal?: AbortSignal): Promise<Record<string, unknown> & { total: number }> {
    const revision = service.spaceAccess.revision, config = service.config.revision;
    if (service.spaceAccess.inFlight && !await service.spaceAccess.settle())
        throw new Error('Cloud connection configuration changed; refresh the memory list');
    if (spaceId && service.spaceAccess.blocked(spaceId))
        throw new Error('Space access has been revoked');
    const data = await service.cloud.call('get/memory', { ...selector, page, size }, {}, { signal });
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

function bindingFilter(params: URLSearchParams) {
    const agent = params.get('agent'), project = params.get('project');
    if (agent || project) return (row: { agentType?: unknown; projectId?: unknown }) =>
        (!agent || row.agentType === agent) && (!project || row.projectId === project);
}

// Use the last synchronized inventory. A page read never starts another Space refresh.
export async function topicScope(service: PluginService, params: URLSearchParams) {
    const revision = service.config.revision;
    if (service.spaceAccess.inFlight) await service.spaceAccess.settle();
    const list = service.spaceAccess.currentSpaces();
    if (revision !== service.config.revision || !list) return;

    const matches = bindingFilter(params);
    const bindings = currentBindings(service);
    const roots = new Map<string, Set<string>>();
    const matching = new Set<string>();
    for (const binding of bindings) {
        const id = String(binding.spaceId);
        if (!roots.has(id)) roots.set(id, new Set());
        roots.get(id)!.add(String(binding.root));
        if (matches?.(binding)) matching.add(id);
    }
    const names = new Map<string, string>();
    for (const item of list) {
        const { space_id, space_name } = object(item);
        if (typeof space_id !== 'string' || !space_id.trim()) throw new Error('Cloud Space list lacks a Space ID');
        if (!matches || matching.has(space_id)) names.set(space_id, typeof space_name === 'string' ? space_name : '');
    }
    const spaces = [...names.keys()].sort().map(space_id => ({
        space_id, space_name: names.get(space_id)!, project_roots: [...(roots.get(space_id) ?? [])],
    }));
    // Keep the binding boundary in the validator, never in the browser response.
    const version = [process.pid, service.store.connectionId(), revision, service.spaceAccess.revision,
        params.get('agent'), params.get('project'), spaces, bindings.filter(row => names.has(String(row.spaceId)))];
    const etag = '"' + createHash('sha256').update(JSON.stringify(version)).digest('hex') + '"';
    return { spaces, etag };
}

export async function scopedTopics(service: PluginService, params: URLSearchParams, etag: string, signal: AbortSignal) {
    const { page, size } = pageRequest(params);
    const spaceId = params.get('space_id')?.trim();
    if (!spaceId) throw new Error('Select a Space');
    const scope = await topicScope(service, params);
    if (scope?.etag !== etag || !scope.spaces.some(space => space.space_id === spaceId)) return;

    const current = async () => (await topicScope(service, params))?.etag === etag;
    let data;
    try {
        data = await readPage(service, { space_id: spaceId, ...dateSelector(params) }, page, size, spaceId, signal);
    } catch (error) {
        signal.throwIfAborted();
        const status = object(error).httpStatus;
        if (status === 401 || status === 403 || !await current()) return;
        throw error;
    }
    if (!await current()) return;
    const result = verifiedTopics(data, spaceId);
    if ((data.space_id !== undefined && data.space_id !== spaceId) || data.current !== page || data.size !== size ||
        data.pages !== Math.ceil(data.total / size) || result.topic_detail_list.length !== Math.min(size, Math.max(0, data.total - (page - 1) * size)))
        invalidResponse('MemOS get/memory returned an inconsistent Topic page');
    return result;
}

async function accountTopics(service: PluginService, params: URLSearchParams, signal?: AbortSignal) {
    const { page, size } = pageRequest(params);
    const dates = dateSelector(params);
    const spaceId = params.get('space_id')?.trim();
    if (spaceId === '') throw new Error('Select a Space');
    if (spaceId) {
        const matches = bindingFilter(params);
        if (matches && !currentBindings(service).some(row => row.spaceId === spaceId && matches(row)))
            return { topic_detail_list: [], total: 0, current: page, size, pages: 0 };
        const data = await readPage(service, { space_id: spaceId, ...dates }, page, size, spaceId, signal);
        verifyPage(data.topic_detail_list, spaceId);
        return data;
    }
    const revision = service.config.revision;
    const scope = await topicScope(service, params);
    if (revision !== service.config.revision) throw new Error('Cloud connection configuration changed; refresh the memory list');
    if (!scope) throw new Error('Refresh the account Space list to verify access');
    const access = service.spaceAccess.revision;
    const spaces = new Map(scope.spaces.map(space => [space.space_id, space]));
    const ids = [...spaces.keys()];
    const data = await topicPage(service, ids, page, size, { dates, signal });
    if (revision !== service.config.revision || service.spaceAccess.invalidated(access, ids))
        throw new Error('Space access changed; refresh the memory list');
    return { ...data, topic_detail_list: data.topic_detail_list.map(topic => ({ ...topic, ...spaces.get(topic.space_id) })) };
}

type TopicQuery = { dates?: ReturnType<typeof dateSelector>; signal?: AbortSignal };

export async function spaceTopicPage(service: PluginService, spaceId: string, page: number, size: number,
    check: () => void, { dates, signal }: TopicQuery = {}) {
    signal?.throwIfAborted();
    const data = await readPage(service, { space_id: spaceId, ...dates }, page, size, spaceId, signal);
    check();
    return verifiedTopics(data, spaceId);
}

function verifiedTopics(data: Record<string, unknown> & { total: number }, spaceId: string) {
    const topics = verifyPage(data.topic_detail_list, spaceId);
    return { total: data.total, current: data.current, size: data.size, pages: data.pages,
        topic_detail_list: topics.map(topic => ({ ...topic, space_id: spaceId })) };
}

export async function topicPage(service: PluginService, spaceIds: string[], page: number, size: number,
    query: TopicQuery = {}, assertBindings?: () => void) {
    const revision = service.config.revision;
    const rows = [];
    const offset = (page - 1) * size;
    let total = 0;
    // Stable space order lets us skip non-overlapping pages. Sequential reads occupy at most one cloud slot.
    for (const spaceId of [...new Set(spaceIds)].sort()) {
        const fetchPage = (number: number) => spaceTopicPage(service, spaceId, number, size, () => {
            assertBindings?.();
            if (revision !== service.config.revision) throw new Error('Cloud connection configuration changed; refresh the memory list');
        }, query);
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

function pageRequest(params: URLSearchParams) {
    const page = Number(params.get('page') ?? '1'), size = Number(params.get('size') ?? '10');
    if (!Number.isSafeInteger(page) || page < 1 || !Number.isSafeInteger(size) || size < 1 || size > 50)
        throw new Error('Page must be a positive integer and page size must be an integer from 1 to 50');

    return { page, size };
}

export async function memoryPage(service: PluginService, params: URLSearchParams, view: 'topics' | 'entries', signal?: AbortSignal) {
    if (view === 'topics') return accountTopics(service, params, signal);
    const { page, size } = pageRequest(params);
    const topicId = params.get('topic_id')?.trim(), type = params.get('type');
    if (!topicId) throw new Error('Select a Topic');
    if (type !== 'decision' && type !== 'experience' && type !== 'timeline') throw new Error('Select a valid record category');
    const spaceId = params.get('space_id')?.trim();
    const result = await readPage(service, { topic_id: topicId, type }, page, size, spaceId);
    if (spaceId && typeof result.space_id === 'string' && result.space_id !== spaceId)
        invalidResponse('Topic does not belong to the requested Space');
    return result;
}
