import { readSourceMessages } from '../server/personal.ts';
import { taskStatus } from '../server/task-status.ts';
import { entryPage } from '../server/list.ts';
import { FileBusy } from '../server/file-io.ts';
import type { SearchIdentity } from '../server/search-identity.ts';
import type { PluginService } from '../server/service.ts';
import { object } from '../adapters/_shared/transcript.ts';
import { contextScope, invalidResponse, projectAccess, readDetail } from '../server/memory-access.ts';
import { operationFailure, type ErrorDetail } from '../cloud/errors.ts';
import { normalizeMessages } from '../attachments/normalize.ts';
import { addMemory } from '../server/add.ts';
import { spaceTopicPage } from '../server/memory-browser.ts';
import { projectSearchContent } from '../recall/format.ts';
import { validateMcpCall } from './tools.ts';
export interface McpResult {
    ok: boolean;
    status: string;
    data: unknown;
    error: ErrorDetail | null;
}
const fail = (status: string, message: string, data: unknown = null): McpResult => ({ ok: false, status, data, error: { message } });
const success = (data: unknown, status = 'OK'): McpResult => ({ ok: true, status, data, error: null });
/** All hosts share this boundary. Only verified context, eight names and business args enter. */
export async function executeMcpTool(service: PluginService, body: Record<string, unknown>, search?: SearchIdentity): Promise<McpResult> {
    if (!body || typeof body !== 'object' || Array.isArray(body) || Object.keys(body).some(key => !['name', 'arguments', 'context'].includes(key)))
        return fail('INVALID_INPUT', 'Invalid MCP request');
    const inputArgs = body.arguments === undefined ? {} : body.arguments;
    const invalid = validateMcpCall(body.name, inputArgs);
    if (invalid)
        return fail('INVALID_INPUT', invalid);
    if (service.spaceAccess.inFlight && !await (search ? search.wait(() => service.spaceAccess.settle()) : service.spaceAccess.settle()))
        return fail('UNAVAILABLE', 'Cloud connection changed during the request');
    const identity = await service.mcpContext(body.context, search);
    if (!identity)
        return { ok:false, status:'CONTEXT_MISSING', data:null, error:{ message:'Valid current host context is required', code:service.contextFailure(body.context, 'mcp') } };
    const args = inputArgs as Record<string, any>, name = String(body.name);
    if (name === 'get_source_messages') {
        return readSourceMessages(service, { conversation_id: args.conversation_id,
            ...(args.limit !== undefined ? { message_limit_number: args.limit } : {}),
            ...(args.result_ref ? { result_ref: args.result_ref } : {}) }, identity, true);
    }
    const scope = contextScope(service, identity);
    if (!scope?.spaceIds.length || scope.connectionId !== service.store.connectionId())
        return fail('NOT_BOUND', 'No usable project Space binding');
    const targets = args.space_id ? [args.space_id] : args.space_ids;
    const { assertBindings, assertCurrentContext, readOwnedMemory } = projectAccess(service, scope, () => service.mcpContext(body.context, search), targets);
    const isAllowedSpace = (id: unknown) => typeof id === 'string' && scope.spaceIds.includes(id);
    try {
        // The identity above is still current unless a binding refresh intervened.
        if (search && !service.spaceAccess.inFlight) assertBindings();
        else await (search ? search.wait(assertCurrentContext) : assertCurrentContext());
        if (name === 'search_project_memory') {
            const spaces: string[] = args.space_ids ?? scope.spaceIds;
            if (!spaces.every(isAllowedSpace))
                return fail('OUT_OF_SCOPE', 'Space is outside the current project');
            const data = await service.cloud.callRaw('search/memory', { user_id: service.config.value.uploadUserId, query: args.query, space_ids: spaces, include_memory_view: ['project'] }, {},
                search ? service.searchCloudBudget(search, assertCurrentContext) : { beforeSend: assertCurrentContext });
            if (service.spaceAccess.inFlight) await service.spaceAccess.settle();
            assertBindings();
            if (!data.project_detail_list || typeof data.project_detail_list !== 'object' || Array.isArray(data.project_detail_list))
                invalidResponse('Cloud response lacks project search results');
            const source = object(data.project_detail_list), project: Record<string, unknown[]> = {};
            for (const group of ['topics', 'decisions', 'experiences', 'timelines', 'episodes', 'messages']) {
                const hits = source[group];
                if (hits !== undefined && !Array.isArray(hits))
                    invalidResponse('Invalid project search response');
                project[group] = [];
                for (const hit of hits ?? []) {
                    const row = object(hit);
                    if (typeof row.space_id === 'string') {
                        if (spaces.includes(row.space_id))
                            project[group].push(row);
                    }
                    else if (typeof row.id === 'string') {
                        const {value: verified} = await readDetail(service, row.id, scope.spaceIds, assertBindings);
                        if (typeof verified.space_id === 'string' && spaces.includes(verified.space_id))
                            project[group].push({ ...row, space_id: verified.space_id });
                    }
                }
            }
            assertBindings();
            const count = Object.values(project).reduce((total, rows) => total + rows.length, 0);
            return success({ project_detail_list: project, content: projectSearchContent(project) }, count ? 'FOUND' : 'EMPTY');
        }
        if (name === 'list_topics') {
            if (args.space_id !== undefined && !isAllowedSpace(args.space_id))
                return fail('OUT_OF_SCOPE', 'Space is outside the current project');
            const targets = args.space_id === undefined ? [...new Set(scope.spaceIds)].sort() : [args.space_id];
            const spaces = [];
            for (const space_id of targets) {
                const page = await spaceTopicPage(service, space_id, args.page ?? 1, args.size ?? 10, assertBindings);
                if (targets.length === 1) return success(page);
                spaces.push({ space_id, ...page });
            }
            return success({ spaces });
        }
        if (name === 'list_memories') {
            const { data, rows, spaceId } = await entryPage(service, scope.spaceIds, args.topic_id, args.type,
                args.page ?? 1, args.size ?? 10, assertBindings);
            return success({ total: data.total, current: data.current, size: data.size, pages: data.pages,
                entry_detail_list: rows.map(row => ({ ...row, space_id: spaceId })) });
        }
        if (name === 'get_memory')
            return success((await readOwnedMemory(args.memory_id)).value);
        if (name === 'add_materials' || name === 'add_conclusions') {
            if (args.space_id !== undefined && !isAllowedSpace(args.space_id))
                return fail('OUT_OF_SCOPE', 'Space is outside the current project');
            await assertCurrentContext();
            let messages: unknown[];
            try {
                messages = await normalizeMessages(args.messages ?? [], { cwd: scope.root, restrictToRoot: true });
            } catch (error) {
                return fail('INVALID_INPUT', error instanceof Error ? error.message : 'Invalid attachment');
            }
            const input = name === 'add_materials' ? { messages }
                : { messages, conclusions: args.conclusions.map((text: string) => 'Conclusion\n' + text) };
            const target = args.space_id === undefined ? {} : { spaceId: args.space_id };
            const result = await addMemory(service, { context: identity.token, ...target, input }, { scopeId: scope.id, assertBindings });
            return { ...result, data: { ...object(result.data), kind: name === 'add_materials' ? 'materials' : 'conclusions' } };
        }
        return await taskStatus(service, args, scope, assertBindings);
    }
    catch (error) {
        if (error instanceof FileBusy) throw error;
        return operationFailure(error, service.error(error));
    }
}
