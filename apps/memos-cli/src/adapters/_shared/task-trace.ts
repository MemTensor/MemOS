import { cursorMetadata } from '../cursor-cli/source.ts';
import { harnessMessage } from '../deepseek-harness/history.ts';
import { executionMessage } from '../pi/messages.ts';
import { withoutPrimeContext } from '../prime-agent/messages.ts';
import { normalizeCodexContent } from '../codex-cli/content-normalizer.ts';
import { codexMessage, codexMetadata } from '../codex-cli/messages.ts';
import { normalizeClaudeMessage } from '../claude-code/server-tools.ts';
import type { Message, TraceInput } from '../types.ts';
import { asMessage, messageMetadata, object } from './transcript.ts';
import { withoutReasoning } from './reasoning.ts';
import { internalDroidRecord } from '../factory-droid/hooks.ts';
import { internalKimiRecord, normalizeKimiRecord } from '../kimi-code/wire.ts';
import { internalClaudeRecord } from '../claude-code/compaction.ts';
import { internalCodeBuddyRecord } from '../codebuddy-cli/hooks.ts';
import { internalQwenWorkRecord } from '../qwenwork-cn/engine.ts';
import { internalQwenRecord } from '../qwen-code/hooks.ts';
import { grokMessage, internalGrokRecord } from '../grok-build/transcript.ts';
import { internalDcodeRecord } from '../deepagents-dcode/hooks.ts';
import { internalWorkBuddyRecord, normalizeWorkBuddyRecord, workBuddyMetadata } from '../workbuddy/normalize.ts';

/** Host-generated context is not evidence of a prompt, answer or turn boundary. */
export function isInternalTranscriptRecord(agentType: string, raw: Record<string, unknown>): boolean {
  switch (agentType) {
    case 'claude-code': return internalClaudeRecord(raw);
    case 'workbuddy': return internalWorkBuddyRecord(raw);
    case 'codebuddy-cli': return internalCodeBuddyRecord(raw);
    case 'qwenwork-cn': return internalQwenWorkRecord(raw);
    case 'qwen-code': return internalQwenRecord(raw);
    case 'grok-build': return internalGrokRecord(raw);
    case 'deepagents-dcode': return internalDcodeRecord(raw);
    case 'kimi-code': return internalKimiRecord(raw);
    case 'factory-droid': return internalDroidRecord(raw);
    default: return false;
  }
}

/** Only task messages enter storage/upload; host bookkeeping has no fallback message. */
export function normalizeTaskTrace(agentType: string, record: TraceInput): TraceInput | undefined {
  if (isInternalTranscriptRecord(agentType, object(record.raw))) return;
  if (agentType === 'workbuddy') record = normalizeWorkBuddyRecord(record);
  if (agentType === 'kimi-code') record = normalizeKimiRecord(record);
  if (agentType === 'deepseek-harness') {
    const native = harnessMessage(record);
    if (!native) return;
    record = native;
  }
  const raw = object(record.raw);
  let message = record.message ?? asMessage(raw);
  if (!message && agentType === 'codex-cli') message = codexMessage(raw);
  if (!message && agentType === 'grok-build') message = grokMessage(raw);
  if (agentType === 'pi' || agentType === 'prime-agent') message = executionMessage(raw) ?? message;
  if (!message) return undefined;
  if (agentType === 'codex-cli' && message.role === 'user' && raw.codexInputChecked !== true) {
    const payload = object(raw.payload);
    const source = payload.item ?? raw.payload ?? raw;
    const { content } = normalizeCodexContent({ ...object(source), ...message });
    message = { ...message, content };
  }
  if (agentType === 'claude-code' || agentType === 'claude-cowork') message = normalizeClaudeMessage(message);
  const candidates = [raw, object(raw.message), object(raw.payload), object(raw.data), message];
  const source = message.source;
  if (candidates.some(value => isInjected({ ...value, source: value.source ?? source }))) return undefined;
  message = { ...message, role: message.role === 'toolResult' ? 'tool' : message.role };
  if (!['user', 'assistant', 'tool'].includes(message.role)) return undefined;
  message = Object.fromEntries(Object.entries(message).filter(([key]) => !['model', 'usage', 'signature', 'tools', 'tool_definitions', 'tool_catalog', 'skill_catalog', 'skills', 'system', 'system_prompt', 'systemPrompt', 'instructions', 'stop_reason', 'stop_sequence', 'stop_details', 'diagnostics', 'context_management', 'container', 'user_email', 'cursor_version', 'workspace_roots', 'transcript_path', 'hook_event_name', 'session_id', 'conversation_id', 'generation_id', 'duration'].includes(key))) as Message;
  message = withoutReasoning(message, raw);
  if (message.role !== 'tool' && Array.isArray(message.content)) message.content = taskContent(message.content);
  if (!message.tool_calls?.length && (message.content === '' || Array.isArray(message.content) && !message.content.length)
      && message.role !== 'tool') return undefined;
  // Claude-style transcript tool results use the user role but are execution output.
  if (message.role === 'user' && Array.isArray(message.content) && message.content.length && message.content.every(part => object(part).type === 'tool_result')) {
    const blocks = message.content;
    message = { ...message, role: 'tool', ...(blocks.length === 1 ? { tool_call_id: object(blocks[0]).tool_use_id } : {}) };
  }
  if (message.role === 'tool' && !message.tool_call_id && typeof message.toolCallId === 'string') message.tool_call_id = message.toolCallId;
  if (agentType === 'prime-agent' && message.role === 'user') {
    message = { ...message, content: withoutPrimeContext(message.content) };
  }
  message = agentType === 'codex-cli' ? codexMetadata(message,raw) : messageMetadata(message,raw);
  // Keep only source evidence needed for identity, ordering and replay. A second
  // unfiltered body in raw would bypass the same boundary applied to message.
  const retainedRaw: Record<string, unknown> = {};
  for (const key of ['type', 'id', 'uuid', 'seq', 'createdAt', 'turn_id', 'turnId', 'generation_id', 'root_turn_id', 'parent_turn_id', 'hook_event_name', 'sourceOrdinal', 'sourcePart']) {
    if (['string', 'number'].includes(typeof raw[key])) retainedRaw[key] = raw[key];
  }
  if (['UserPromptSubmit','Stop'].includes(String(raw.hook_event_name)) && typeof (raw.message_id ?? raw.messageId) === 'string')
    retainedRaw.message_id = raw.message_id ?? raw.messageId;
  for (const key of ['data', 'payload', 'info']) {
    const value = object(raw[key]), metadata: Record<string, unknown> = {};
    for (const field of ['type', 'id', 'turn_id', 'root_turn_id', 'parent_turn_id']) {
      if (['string', 'number'].includes(typeof value[field])) metadata[field] = value[field];
    }
    if (agentType === 'codex-cli' && typeof value.call_id === 'string') metadata.call_id = value.call_id;
    if (typeof object(value.item).type === 'string') metadata.item = { type: object(value.item).type };
    if (Object.keys(metadata).length) retainedRaw[key] = metadata;
  }
  if (agentType === 'codex-cli' && message.role === 'user') retainedRaw.codexInputChecked = true;
  if (agentType === 'cursor-cli') cursorMetadata(raw, retainedRaw);
  if (Array.isArray(raw.bindCallIds)) retainedRaw.bindCallIds = raw.bindCallIds.filter((id: unknown) => typeof id === 'string');
  // Keep the distinction between literal stdout and an adapter-encoded object
  // without retaining another copy of the host response.
  if (message.role === 'tool') {
    const output = raw.tool_response ?? raw.toolResult ?? raw.tool_output;
    if (typeof output === 'string' || output && typeof output === 'object') retainedRaw.toolOutputKind = typeof output;
    else if (raw.toolOutputKind === 'string' || raw.toolOutputKind === 'object') retainedRaw.toolOutputKind = raw.toolOutputKind;
  }
  retainedRaw.message = message;
  if (agentType === 'workbuddy') workBuddyMetadata(raw, retainedRaw);
  return { ...record, raw: retainedRaw, message };
}

const hostKinds = new Set(['system-prompt', 'runtime-context', 'skill-catalog', 'tool-catalog',
  'environment-context', 'agents-md.instructions', 'environments.environment-context', 'developer-instructions']);

export function isInjected(value: Record<string, unknown>): boolean {
  const source = object(value.source).kind ?? value.source;
  return value.isMeta === true
    || (value.isSynthetic === true || value.synthetic === true) && !['user', 'model', 'tool', 'subagent'].includes(String(source))
    || value.customType === 'memos-project-memory'
    || ['memos-project-memory', 'time-context', 'extension'].includes(String(source))
    || typeof source === 'string' && hostKinds.has(source.toLowerCase().replaceAll('_', '-'))
    || typeof value.type === 'string' && hostKinds.has(value.type.toLowerCase().replaceAll('_', '-'));
}

function taskContent(content: unknown[]): unknown[] {
  return content.filter(part => !isInjected(object(part))).map(part => {
    const block = object(part);
    if (['tool_result', 'tool-result', 'function_call_output'].includes(String(block.type))) return part;
    if (Array.isArray(block.content)) return { ...block, content: taskContent(block.content) };
    if (['thinking', 'reasoning', 'text', 'input_text', 'output_text'].includes(String(block.type))) {
      const { signature: _signature, ...readable } = block;
      return readable;
    }
    return part;
  });
}
