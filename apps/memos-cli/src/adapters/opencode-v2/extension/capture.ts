import type { TraceInput } from '../../types.ts';
import type { Data } from '../../_shared/native-bridge.ts';
import { messagePart } from '../../_shared/transcript.ts';
import { messageRecords } from '../../opencode/records.ts';

/** Project native parts to task evidence before raw or message leaves the adapter. */
export function captureRecords(info: Data, parts: string | Data[], nativeTurnId: string): TraceInput[] {
  if (!info.id || !['user', 'assistant', 'tool'].includes(info.role) || info.synthetic || info.isMeta) return [];
  const { records, time, add, call, result } = messageRecords(info,nativeTurnId);
  if (info.role === 'tool') {
    result(info.tool_call_id, parts, info.isError === true, time);
    return records;
  }
  const blocks = typeof parts === 'string' ? [{ type: 'text', text: parts }] : parts;
  if (info.role === 'user') {
    const content = blocks.filter(part => part.type === 'text' && !part.synthetic && !part.ignored && typeof part.text === 'string').map(part => part.text).join('\n');
    if (content.trim()) add(`message:${info.id}`, { role: 'user', content }, time);
    return records;
  }
  // V2 stores private reasoning inline. Live events only number the visible parts.
  const visible = Array.isArray(info.content) ? blocks.filter(part => part.type !== 'reasoning') : blocks;
  for (const [index, part] of visible.entries()) {
    if (part.synthetic || part.ignored) continue;
    if (part.type === 'text' && typeof part.text === 'string' && part.text.trim()) {
      add(`message:${info.id}:text:${part.id ?? index}`, messagePart({ role: 'assistant', content: part.text }, `text:${part.id ?? index}`, { role: 'assistant', content: '', id: info.id }), time);
    } else if (part.type === 'tool' && part.state) {
      const state = part.state;
      if (state.status === 'pending') continue;
      const id = part.callID ?? part.id;
      call(id, part.tool ?? part.name, state.input, state.time?.start ?? part.time?.ran);
      const end = state.time?.end ?? part.time?.completed;
      if (state.status === 'completed') result(id, state.output ?? state.content, false, end);
      if (state.status === 'error' || state.status === 'failed') {
        const failure = state.error != null && state.content != null
          ? { error: state.error, content: state.content } : state.error ?? state.content;
        result(id, failure, true, end);
      }
    } else if (part.type === 'tool-call') {
      call(part.toolCallId, part.toolName, part.input, part.time?.start ?? part.timestamp ?? time);
    } else if (part.type === 'tool-result') {
      result(part.toolCallId, part.output, part.isError === true, part.time?.end ?? part.timestamp);
    }
  }
  for (const item of info.tool_calls ?? []) call(item.id, item.function?.name, item.function?.arguments, time);
  return records;
}
