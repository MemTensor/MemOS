import { encoded } from '../_shared/tool-result.ts';
import type { Message, TraceInput } from '../types.ts';
import { asMessage, object } from '../_shared/transcript.ts';

/** Kimi also labels reminders, notifications and automatic skill expansions as users. */
export function internalKimiRecord(raw: Record<string, unknown>): boolean {
  const message = object(raw.message), origin = object(message.origin ?? raw.origin);
  if (['context.apply_compaction','compaction.started','compaction.completed','full_compaction.begin','full_compaction.cancel'].includes(String(raw.type))
      || origin.kind === 'compaction_summary' || origin.kind === 'injection') return true;
  if ((message.role ?? raw.role) !== 'user' || !origin.kind || origin.kind === 'user') return false;
  return !(['skill_activation','plugin_command'].includes(String(origin.kind)) && origin.trigger === 'user-slash');
}

function toolCall(id: unknown, name: unknown, args: unknown) {
  if (typeof id !== 'string' || typeof name !== 'string') return;
  return { id, type: 'function', function: { name, arguments: typeof args === 'string' ? args : JSON.stringify(args) } };
}

/** Keep the wire envelope's native clock and the transcript reader's stable source identity. */
export function normalizeKimiRecord(record: TraceInput): TraceInput {
  const raw = object(record.raw);
  const event = raw.type === 'context.append_loop_event' ? object(raw.event) : raw;
  let message: Message | undefined;
  if (event.type === 'content.part' && event.part) {
    message = { role: 'assistant', content: [event.part] };
  } else if ((event.type === 'tool.call' || event.type === 'tool.call.started') && event.toolCallId) {
    const call = toolCall(event.toolCallId, event.name, event.argsRaw ?? event.arguments ?? event.args);
    if (call) message = { role: 'assistant', content: '', tool_calls: [call] };
  } else if (event.type === 'tool.result' && event.result !== undefined) {
    const result = object(event.result);
    const body = Object.hasOwn(result, 'output') ? result.output : event.result;
    const content = typeof body === 'string' || Array.isArray(body) ? body : JSON.stringify(body);
    message = { role: 'tool', content, tool_call_id: event.toolCallId, ...(result.isError === true ? { isError: true } : {}) };
    return { ...record, raw: { ...raw, toolOutputKind: typeof body }, message };
  } else {
    message = record.message ?? asMessage(raw);
  }
  if (!message) return record;
  const { toolCalls, toolCallDisplays, llmTiming, ...clean } = message;
  if (clean.role === 'assistant' && Array.isArray(toolCalls) && toolCalls.length) {
    clean.tool_calls = toolCalls.map(object).map(call => toolCall(call.id, call.name, call.arguments)).filter(call => !!call);
  }
  if (Array.isArray(clean.content) && clean.role !== 'tool') {
    clean.content = clean.content.filter(part => {
      const block = object(part);
      return clean.role === 'assistant' ? block.type !== 'think'
        : !(block.type === 'text' && object(block.meta).source === 'user prompt submit hook');
    });
  }
  return { ...record, message: clean };
}

export function kimiToolResult(raw:Record<string,unknown>,body:string) {
  if(raw.type!=='tool.result')return;
  const value=encoded(body);
  if(typeof value==='string')return value;
}
