import { randomUUID } from 'node:crypto';
import { homedir } from 'node:os';
import { isAbsolute, join } from 'node:path';
import { isDeepStrictEqual } from 'node:util';
import { validateMcpCall } from '../../mcp/tools.ts';
import { callKey } from '../_shared/call-key.ts';
import { serviceRequest } from '../_shared/client.ts';
import { hostShellHook } from '../_shared/shell.ts';
import { object, textField, transcriptLines } from '../_shared/transcript.ts';
import { userIdentity } from '../_shared/user-identity.ts';
import { engineTurn } from './engine.ts';

const agentType = 'qwenwork-cn';
const field = '__memos_qwenwork_call';
const prefix = 'mcp__memos__';
const memosCommand = /^[ \t]*(?:\/[^\s]+\/)?memos[ \t]/;

// OpenCode persists the tool_use before invoking the command hook. Join that
// exact call to its user message; never borrow a newer turn in the same session.
async function toolTurn(raw: Record<string, unknown>, sessionId: string, callId: string) {
  let path = textField(raw, 'transcript_path');
  if (!path) return;
  if (path.startsWith('~/')) path = join(homedir(), path.slice(2));
  if (!isAbsolute(path)) return;
  let turn: string | undefined, matched = false;
  for await (const line of transcriptLines(path)) {
    if (!line.trim()) continue;
    const row = object(JSON.parse(line)), message = object(row.message);
    if (row.sessionId !== sessionId) return;
    const parts = Array.isArray(message.content) ? message.content.map(object) : [];
    if (message.role === 'user' && !(parts.length && parts.every(p => p.type === 'tool_result'))) {
      if (matched) return;
      turn = userIdentity(row, agentType)?.nativeTurnId;
    }
    for (const part of parts) {
      if (part.type === 'tool_result' && part.tool_use_id === callId) return;
      if (part.type !== 'tool_use' || part.id !== callId) continue;
      if (!turn || matched || message.role !== 'assistant' || part.name !== raw.tool_name ||
          !isDeepStrictEqual(part.input, raw.tool_input)) return;
      matched = true;
    }
  }
  return matched ? turn : undefined;
}

export async function qwenworkToolHook(event: string, input: unknown) {
  const raw = object(input), tool = textField(raw, 'tool_name');
  const sessionId = textField(raw, 'session_id'), callId = textField(raw, 'tool_use_id');
  const bash = tool === 'mcp__workspace__bash';
  if (!sessionId || !callId || !tool || (!bash && !tool.startsWith(prefix)) || engineTurn(raw)) return;
  const owner = { agentType, sessionId, callId };
  const args = object(raw.tool_input);
  if (event === 'PostToolUse' || event === 'PostToolUseFailure') {
    if (bash && typeof args.command === 'string' && !memosCommand.test(args.command) &&
        !args.command.startsWith('MEMOS_PM_TOOL_CALL=')) return;
    if (!bash) delete args[field];
    await serviceRequest(bash ? '/api/shell-call/end' : '/api/qwenwork-mcp/end', owner).catch(() => {});
    return;
  }
  if (event !== 'PreToolUse' || raw.agent_id || raw.agentId || raw.subagent_id || raw.parent_tool_use_id ||
      raw.parent_tool_call_id || raw.tool_input_truncated || raw.prompt_id || raw.promptId || raw.generation_id ||
      [raw.sessionId, raw.rootConversationId].some(id => id !== undefined && id !== sessionId) ||
      [raw.tool_call_id, raw.toolUseId, raw.call_id].some(id => id !== undefined && id !== callId)) return;
  const name = tool.slice(prefix.length);
  if (bash) {
    if (typeof args.command !== 'string' || !memosCommand.test(args.command)) return;
  } else if (validateMcpCall(name, raw.tool_input) || (raw.mcp_server_name !== undefined && raw.mcp_server_name !== 'memos')) return;
  const turnId = await toolTurn(raw, sessionId, callId).catch(() => undefined);
  if (!turnId || [raw.turn_id, raw.turnId].some(id => id !== undefined && id !== turnId)) return;
  if (bash) return hostShellHook(agentType, event, { ...raw, turn_id: turnId });

  // The workspace proxy drops invocation metadata. Only the single-use opaque
  // reference travels with the tool, and it is removed before business validation.
  const nonce = randomUUID();
  const result = await serviceRequest('/api/qwenwork-mcp/register', { ...owner, turnId, args: { name, args, nonce } }).catch(() => undefined);
  if (result?.registered !== true) return;
  return { hookSpecificOutput: { hookEventName: 'PreToolUse',
    updatedInput: { ...args, [field]: { key: callKey(sessionId, callId), nonce } } } };
}

export function qwenworkMcpRequest(input: unknown) {
  const message = object(input), params = object(message.params);
  if (message.method !== 'tools/call' || !Object.hasOwn(object(params.arguments), field)) return;
  const { [field]: carrier, ...args } = object(params.arguments);
  const { key, nonce } = object(carrier), { name, _meta } = params;
  return {
    input: { ...message, params: { ...params, arguments: args } },
    context: async () => {
      if (typeof key !== 'string' || !/^[\w-]{43}$/.test(key) || typeof nonce !== 'string' ||
          Object.keys(object(carrier)).length !== 2) return '';
      if (_meta !== undefined && (object(_meta) !== _meta || Object.keys(_meta).some(k => k !== 'progressToken'))) return '';
      const result = await serviceRequest('/api/qwenwork-mcp/redeem', { agentType, key, args: { name, args, nonce } });
      return textField(object(result), 'context') ?? '';
    },
  };
}
