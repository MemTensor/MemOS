import { toolEvidence } from '../_shared/tool-protocol.ts';
import { object } from '../_shared/transcript.ts';

type Item = Record<string, any>;

/** Legacy EventMsg variants retain call_id; paginated TurnItems carry the same identity as id. */
export function legacyItem(event: Item): Item | undefined {
    const id = event.call_id;
    switch (event.type) {
        case 'web_search_end': return { ...event, type: 'WebSearch', id };
        case 'image_generation_end': return { ...event, type: 'ImageGeneration', id };
        case 'patch_apply_end': return { ...event, type: 'FileChange', id };
        case 'sub_agent_activity': return { ...event, type: 'SubAgentActivity', id: event.event_id };
        case 'mcp_tool_call_end': {
            const { Ok, Err } = object(event.result);
            if (Ok == null && Err == null) return;
            const failed = Err != null || object(Ok).isError === true;
            return { ...object(event.invocation), type: 'McpToolCall', id, result: Ok, error: Err, status: failed ? 'failed' : 'completed' };
        }
    }
}

interface Tool {
    name: string;
    input: unknown;
    output?: unknown;
}

/** The extension and hosted ImageGeneration variants use different field casing.
 * Keep only references; result and image.result may contain bare base64. */
function generation(item: Item): Tool {
    return {
        name: 'image_generation',
        input: { revised_prompt: item.revised_prompt ?? item.revisedPrompt },
        output: { status: item.status, saved_path: item.saved_path ?? item.savedPath, file_id: item.image?.fileId, failure: item.failure },
    };
}

function search(item: Item): Tool {
    return { name: 'web_search', input: { query: item.query, action: item.action }, output: item.results ?? item.result ?? item.output };
}

export function collaborationAction(name: string) {
    const action = name.replace(/^(?:collaboration|multi_agent_v\d+)[.]/, '');
    return action === 'wait' ? 'wait_agent' : action;
}

export function privateCollaboration(name: string) {
    return ['send_message', 'followup_task', 'interrupt_agent', 'list_agents', 'spawn_agent',
        'send_input', 'resume_agent', 'wait_agent', 'close_agent'].includes(collaborationAction(name));
}

/** Extension.kind, TurnItem.type and ResponseItem.type are distinct wire enums. */
export function completedTool(item: Item, response: boolean): Tool | undefined {
    if (response) {
        if (item.type === 'file_search_call') return { name: 'file_search', input: { queries: item.queries }, output: item.results ?? undefined };
        if (item.type === 'code_interpreter_call') return {
            name: 'code_interpreter', input: { code: item.code, container_id: item.container_id }, output: item.outputs ?? undefined,
        };
        if (item.type === 'web_search_call') return search(item);
        if (item.type === 'image_generation_call') return generation(item);
        return;
    }
    switch (item.type) {
        case 'Extension':
            if (item.kind === 'web.search') return search(item);
            if (item.kind === 'image_gen.generation') return generation(item);
            // This display item only states how long sleep was requested.
            if (item.kind === 'clock.sleep') return { name: 'clock.sleep', input: { duration_ms: item.durationMs } };
            return;
        case 'WebSearch': return search(item);
        case 'ImageGeneration': return generation(item);
        case 'CollabAgentToolCall': {
            const { tool, receiver_thread_ids, status } = item;
            if (typeof tool !== 'string' || !privateCollaboration(tool)) return;
            const finished = ['completed', 'failed', 'interrupted'].includes(status);
            return {
                name: 'collaboration.' + collaborationAction(tool),
                input: { receiver_thread_ids },
                output: finished ? { status, receiver_thread_ids } : undefined,
            };
        }
        case 'DynamicToolCall':
            return {
                name: item.namespace ? item.namespace + '.' + item.tool : item.tool, input: item.arguments,
                output: item.error != null ? { error: item.error, content_items: item.content_items } : item.content_items ?? (typeof item.success === 'boolean' ? { success: item.success } : undefined),
            };
        case 'CommandExecution':
            return { name: 'exec_command', input: { command: item.command, cwd: item.cwd }, output: item.aggregated_output ?? item.result };
        case 'McpToolCall':
            return { name: 'mcp__' + item.server + '__' + item.tool, input: item.arguments, output: item.result ?? item.error };
        case 'FileChange':
            return { name: 'apply_patch', input: item.changes, output: item.result ?? { stdout: item.stdout, stderr: item.stderr, status: item.status } };
        case 'ImageView':
            return { name: 'view_image', input: { path: item.path }, output: item.result };
    }
}

/** Definitions returned by discovery are not tool executions. */
export function toolSearchSummary(item: Item) {
    const tools = Array.isArray(item.tools) ? item.tools : [];
    return { execution: item.execution, status: item.status, count: tools.length,
        names: tools.map(tool => object(tool).name).filter(name => typeof name === 'string') };
}

/** Only completed TurnItems may supply a display mirror. Child dispatch
 * requires the native protocol, even if its fields look like a regular tool. */
export function displayEvidence(item: Item) {
    const extension = item.type === 'Extension' && typeof item.kind === 'string' && item.kind.trim();
    const collaboration = item.type === 'CollabAgentToolCall' && typeof item.tool === 'string' && item.tool.trim();
    if (!extension && !collaboration) return;
    const evidence = toolEvidence(item);
    if (evidence?.tool && (collaboration || /^(?:collaboration\.|(?:.*\.)?(?:spawn_agent|send_input|followup_task)$)/.test(item.kind))) return;
    return evidence;
}
