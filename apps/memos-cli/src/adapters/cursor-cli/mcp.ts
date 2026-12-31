import { cursorMcpEvent } from './profile.ts';
import { callKey } from '../_shared/call-key.ts';
import { serviceRequest } from '../_shared/client.ts';
import { object, textField } from '../_shared/transcript.ts';
import { mcpTools, validateMcpCall } from '../../mcp/tools.ts';

const field = '__memos_cursor_call';
const agentType = 'cursor-cli';
type Request = (path: string, body: unknown) => Promise<unknown>;

// Legacy Cursor assigns a random tool_use_id. Only preToolUse can update arguments,
// and only beforeMCPExecution identifies the provider. Never forward the turn token.
export async function cursorMcpHook(event: string, input: unknown, request: Request = serviceRequest) {
    const raw = object(input);
    const sessionId = textField(raw, 'conversation_id'), callId = textField(raw, 'tool_use_id');
    const tool = textField(raw, 'tool_name');
    if (event === 'postToolUse' || event === 'postToolUseFailure') {
        if (!tool?.startsWith('MCP:') || !mcpTools.some(item => item.name === tool.slice(4))) return;
        delete object(raw.tool_input)[field];
        if (sessionId && callId)
            await request('/api/cursor-mcp/end', { agentType, sessionId, callId }).catch(() => {});
        return;
    }
    const turnId = textField(raw, 'generation_id');
    if (!sessionId || !callId || !turnId || sessionId === turnId || raw.agent_id || raw.agentId ||
        raw.subagent_id || raw.parent_tool_call_id || raw.tool_input_truncated) return;
    if ([raw.session_id, raw.sessionId].some(id => id !== undefined && id !== sessionId) ||
        [raw.prompt_id, raw.promptId, raw.turn_id, raw.turnId].some(id => id !== undefined && id !== turnId)) return;

    if (event === 'preToolUse' && tool?.startsWith('MCP:')) {
        if (raw.mcp_server_name !== undefined && raw.mcp_server_name !== 'memos') return;
        if (validateMcpCall(tool.slice(4), raw.tool_input)) return;
        return { permission: 'allow', updated_input: { [field]: callKey(sessionId, callId) } };
    }
    if (event !== cursorMcpEvent || raw.mcp_server_name !== 'memos' || typeof raw.tool_input !== 'string') return;
    let forwarded: unknown;
    try { forwarded = JSON.parse(raw.tool_input); } catch { return; }
    const { [field]: nonce, ...args } = object(forwarded);
    if (nonce !== callKey(sessionId, callId) || validateMcpCall(tool, args)) return;
    await request('/api/cursor-mcp/register', { agentType, sessionId, turnId, callId, args: { name: tool, args, nonce } }).catch(() => {});
    return { permission: 'allow' };
}

export function cursorMcpRequest(input: unknown, request: Request = serviceRequest) {
    const message = object(input), params = object(message.params);
    if (message.method !== 'tools/call') return;
    const { [field]: nonce, ...args } = object(params.arguments);
    const { name, _meta } = params;
    return {
        input: typeof nonce === 'undefined' ? input : { ...message, params: { ...params, arguments: args } },
        context: async () => {
            if (typeof nonce !== 'string' || !/^[A-Za-z0-9_-]{43}$/.test(nonce)) return '';
            if (_meta !== undefined && (!_meta || typeof _meta !== 'object' || Array.isArray(_meta) ||
                Object.keys(_meta).some(key => key !== 'progressToken'))) return '';
            const result = await request('/api/cursor-mcp/redeem', { agentType, key: nonce, args: { name, args, nonce } });
            return textField(object(result), 'context') ?? '';
        },
    };
}
