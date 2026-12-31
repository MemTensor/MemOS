import type { Message } from '../types.ts';
import { object } from '../_shared/transcript.ts';

const serverResults = new Set([
  'web_search_tool_result', 'web_fetch_tool_result', 'tool_search_tool_result',
  'code_execution_tool_result', 'bash_code_execution_tool_result', 'text_editor_code_execution_tool_result',
]);

// Claude places both sides of a server operation in assistant content. Map
// before prose extraction so nested output (notably editor views) stays opaque.
export function normalizeClaudeMessage(message: Message): Message {
  if (message.role !== 'assistant' || !Array.isArray(message.content)) return message;
  const content = message.content.map(part => {
    const block = object(part);
    if (block.type === 'mcp_tool_use') return { ...block, type: 'tool_use', name: `mcp__${block.server_name}__${block.name}` };
    if (block.type === 'mcp_tool_result') return { ...block, type: 'tool_result' };
    if (block.type === 'server_tool_use') return { ...block, type: 'tool_use' };
    if (typeof block.type !== 'string') return part;
    const failed = object(block.content).type === block.type + '_error';
    if (serverResults.has(block.type)) return { ...block, type: 'tool_result', ...(failed ? { is_error: true } : {}) };
    // Keep the expected name local until the complete turn can prove the linkage.
    const match = /^([a-z][a-z0-9_]*)_tool_result$/.exec(block.type);
    if (!match) return part;
    return { type: 'tool_result', tool_use_id: block.tool_use_id, content: block.content,
      expectedTool: match[1], ...(failed || block.is_error === true ? { is_error: true } : {}) };
  });
  return { ...message, content };
}
