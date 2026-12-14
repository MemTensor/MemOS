import type { PluginService } from '../server/service.ts';
import { object } from '../adapters/_shared/transcript.ts';
import { contextScope } from '../server/personal.ts';
import { addMemory } from '../server/add.ts';
import { readPage } from '../server/memory-browser.ts';
import { projectSearchContent } from '../recall/format.ts';
import { validateMcpCall } from './tools.ts';
export interface McpResult {
    ok: boolean;
    status: string;
    data: unknown;
    error: {
        message: string;
    } | null;
}
const fail = (status: string, message: string, data: unknown = null): McpResult => ({ ok: false, status, data, error: { message } });
const success = (data: unknown, status = 'OK'): McpResult => ({ ok: true, status, data, error: null });
function payload(value: unknown): Record<string, any> {
    const result = object(value);
    return Object.hasOwn(result, 'data') ? object(result.data) : result;
}
/** All hosts share this boundary. Only verified context, eight names and business args enter. */
export async function executeMcpTool(service: PluginService, body: Record<string, unknown>): Promise<McpResult> {
    if (!body || typeof body !== 'object' || Array.isArray(body) || Object.keys(body).some(key => !['name', 'arguments', 'context'].includes(key)))
        return fail('INVALID_INPUT', 'Invalid MCP request');
    const invalid = validateMcpCall(body.name, body.arguments);
    if (invalid)
        return fail('INVALID_INPUT', invalid);
    const identity = await service.projectContext(body.context);
    if (!identity)
        return fail('CONTEXT_MISSING', 'Valid current host context is required');
    const args = body.arguments as Record<string, any>, name = String(body.name);
    const revision = service.config.revision;
    // Source IDs are cloud locators; local project bindings do not grant or deny access.
    if (name === 'get_source_messages') {
        try {
            const result = await service.personal.execute('messages', { conversation_id: args.conversation_id, message_limit_number: args.limit ?? 20 });
            if (!await service.projectContext(body.context))
                return fail('CONTEXT_MISSING', 'The user turn changed during the request');
            if (revision !== service.config.revision)
                return fail('UNAVAILABLE', 'Cloud connection changed during the request');
            if (!result.ok)
                return result;
            const data = payload(result.data), rows = data.message_detail_list ?? data.messages ?? data.message_list;
            if (!Array.isArray(rows))
                throw new Error('Cloud response lacks source messages');
            return success({ conversation_id: args.conversation_id, messages: rows.slice(0, args.limit ?? 20) });
        }
        catch (error) {
            return fail('UNAVAILABLE', service.error(error));
        }
    }
    const scope = contextScope(service, identity);
    if (!scope?.spaceIds.length || scope.connectionId !== service.store.connectionId())
        return fail('NOT_BOUND', 'No usable project Space binding');
    const bindings = () => service.store.rows('SELECT spaceId,boundAt FROM bindings WHERE objectId=? AND connectionId=? ORDER BY spaceId', scope.id, scope.connectionId);
    const signature = JSON.stringify(bindings());
    const assertBindings = () => {
        if (revision !== service.config.revision || service.store.memory.get(scope.id)?.enabledAt !== scope.enabledAt || JSON.stringify(bindings()) !== signature)
            throw new Error('Project connection or bindings changed');
    };
    const assertCurrentContext = async () => {
        const current = await service.projectContext(body.context);
        if (!current || contextScope(service, current)?.id !== scope.id)
            throw new Error('Project context changed');
        assertBindings();
    };
    const isAllowedSpace = (id: unknown) => typeof id === 'string' && scope.spaceIds.includes(id);
    const readOwnedMemory = async (id: string): Promise<Record<string, any>> => {
        const result = await service.personal.execute('show', { memory_id: id });
        await assertCurrentContext();
        const value = payload(result.data);
        if (!result.ok || value.id !== id || !isAllowedSpace(value.space_id))
            throw new Error('Object ownership could not be verified in the project');
        return value;
    };
    try {
        await assertCurrentContext();
        if (name === 'search_project_memory') {
            const spaces: string[] = args.space_ids ?? scope.spaceIds;
            if (!spaces.every(isAllowedSpace))
                return fail('OUT_OF_SCOPE', 'Space is outside the current project');
            const data = await service.cloud.callRaw('search/memory', { user_id: service.config.value.userId, query: args.query, space_ids: spaces, include_memory_view: ['project'] });
            await assertCurrentContext();
            if (!data.project_detail_list || typeof data.project_detail_list !== 'object' || Array.isArray(data.project_detail_list))
                throw new Error('Cloud response lacks project search results');
            const source = object(data.project_detail_list), project: Record<string, unknown[]> = {};
            for (const group of ['topics', 'decisions', 'experiences', 'timelines', 'episodes', 'messages']) {
                const hits = source[group];
                if (hits !== undefined && !Array.isArray(hits))
                    throw new Error('Invalid project search response');
                project[group] = [];
                for (const hit of hits ?? []) {
                    const row = object(hit);
                    if (typeof row.space_id === 'string') {
                        if (spaces.includes(row.space_id))
                            project[group].push(row);
                    }
                    else if (typeof row.id === 'string') {
                        const verified = await readOwnedMemory(row.id);
                        if (spaces.includes(verified.space_id))
                            project[group].push({ ...row, space_id: verified.space_id });
                    }
                }
            }
            await assertCurrentContext();
            const count = Object.values(project).reduce((total, rows) => total + rows.length, 0);
            return success({ project_detail_list: project, content: projectSearchContent(project) }, count ? 'FOUND' : 'EMPTY');
        }
        if (name === 'list_topics' || name === 'list_memories') {
            const selector = name === 'list_topics' ? { space_id: args.space_id } : { topic_id: args.topic_id, type: args.type };
            const space = name === 'list_topics' ? args.space_id : (await readOwnedMemory(args.topic_id)).space_id;
            if (!isAllowedSpace(space))
                return fail('OUT_OF_SCOPE', 'Space is outside the current project');
            const data = await readPage(service, selector, args.page ?? 1, args.size ?? 10);
            await assertCurrentContext();
            const key = name === 'list_topics' ? 'topic_detail_list' : 'entry_detail_list';
            const rows = data[key];
            if (!Array.isArray(rows) || rows.some(value => {
                const row = object(value);
                return (row.space_id !== undefined && row.space_id !== space)
                    || (name === 'list_memories' && row.topic_id !== undefined && row.topic_id !== args.topic_id);
            })) throw new Error('Cloud returned conflicting object ownership');
            return success({ total: data.total, current: data.current, size: data.size, pages: data.pages, [key]: rows.map(row => ({ ...object(row), space_id: space })) });
        }
        if (name === 'get_memory')
            return success(await readOwnedMemory(args.memory_id));
        if (name === 'add_materials' || name === 'add_conclusions') {
            if (args.space_id !== undefined && !isAllowedSpace(args.space_id))
                return fail('OUT_OF_SCOPE', 'Space is outside the current project');
            if (!args.space_id && scope.spaceIds.length !== 1)
                return fail('TARGET_REQUIRED', 'Select one target Space', { spaces: scope.spaceIds.map(space_id => ({ space_id })) });
            const space = args.space_id ?? scope.spaceIds[0];
            await assertCurrentContext();
            const submission = service.store.db.prepare('INSERT INTO mcp_submissions(scopeId,connectionId,spaceId,status,createdAt) VALUES(?,?,?,?,?)')
                .run(scope.id, scope.connectionId, space, 'uncertain', new Date().toISOString()).lastInsertRowid;
            // The explicit single target keeps the CLI’s existing all-bindings semantics separate.
            const input = name === 'add_materials' ? { messages: args.messages } : { messages: args.messages ?? [], conclusions: args.conclusions.map((text: string) => 'Conclusion\n' + text) };
            const result = await addMemory(service, { context: body.context, spaceId: space, input }, assertBindings);
            const receipt = result.data?.deliveries[0];
            service.store.db.prepare('UPDATE mcp_submissions SET taskId=?,status=? WHERE id=?').run(receipt && 'taskId' in receipt ? receipt.taskId : null, receipt?.status ?? result.status, submission);
            return { ...result, data: { ...object(result.data), kind: name === 'add_materials' ? 'materials' : 'conclusions' } };
        }
        // Receipt ownership survives Server restarts and also covers existing automatic uploads.
        const receipt = service.store.row(`SELECT spaceId FROM mcp_submissions WHERE taskId=? AND scopeId=? AND connectionId=? AND status='accepted'
   UNION SELECT d.spaceId FROM batch_deliveries d JOIN batches b ON b.id=d.batchId WHERE d.taskId=? AND b.objectId=? AND d.connectionId=?`, args.task_id, scope.id, scope.connectionId, args.task_id, scope.id, scope.connectionId);
        if (!receipt || !isAllowedSpace(receipt.spaceId))
            return fail('OUT_OF_SCOPE', 'Task ownership could not be verified');
        let data: Record<string, unknown>;
        try {
            data = await service.cloud.call('get/status', { task_id: args.task_id });
        }
        catch {
            await assertCurrentContext();
            return fail('UNKNOWN', 'The task was accepted; its processing state could not be confirmed', { task_id: args.task_id, space_id: receipt.spaceId, accepted: true, status: 'unknown' });
        }
        await assertCurrentContext();
        return success({ task_id: args.task_id, space_id: receipt.spaceId, accepted: true, ...data });
    }
    catch (error) {
        return fail('UNAVAILABLE', service.error(error));
    }
}
