import type { Message } from '../types.ts';
import { withoutReasoning } from './reasoning.ts';
import { object } from './transcript.ts';

function toolMessage(message: Message): boolean {
  return message.role === 'tool' || message.role === 'toolResult' || message.tool_calls !== undefined && (!Array.isArray(message.tool_calls) || !!message.tool_calls.length)
    || Array.isArray(message.content) && message.content.some(part => callBlock(part) || resultBlock(part));
}
function text(value: unknown): string {
  if (typeof value === 'string') return value;
  if (Array.isArray(value)) return value.map(text).filter(part => part.trim()).join('\n');
  const part = object(value);
  if (part.type === 'redacted_thinking') return '';
  return text(part.thinking ?? part.text ?? part.summary ?? part.content ?? '');
}

/** Empty prose is not a task record; tool operations remain meaningful even with empty output. */
export function hasTaskContent(message: Message): boolean {
  return toolMessage(message) || !!text(withoutReasoning(message).content).trim();
}

/** Legacy one-to-one body comparison for native reconciliation; uploadMessages owns transport projection. */
export function compactUploadMessage(message: Message): Message | undefined {
  if (toolMessage(message)) return message;
  const content = text(withoutReasoning(message).content);
  return content.trim() ? { role: message.role, content } : undefined;
}

function uploadMeta(message: Message): Record<string, unknown> {
  return Object.fromEntries(['id', 'chat_time', 'role_id', 'role_name'].filter(key => message[key] !== undefined).map(key => [key, message[key]]));
}
function callBlock(value: unknown): boolean {
  return ['tool_use', 'tool-call', 'tool_call', 'toolCall', 'function_call', 'custom_tool_call'].includes(String(object(value).type));
}
function resultBlock(value: unknown): boolean {
  return ['tool_result', 'tool-result', 'toolResult', 'function_call_output', 'custom_tool_call_output'].includes(String(object(value).type));
}
function uploadCall(value: unknown): Record<string, unknown> {
  const call = object(value), fn = object(call.function);
  const args = Object.hasOwn(fn, 'arguments') ? fn.arguments : Object.hasOwn(call, 'arguments') ? call.arguments : Object.hasOwn(call, 'input') ? call.input : call.args;
  const id = call.id ?? call.call_id ?? call.toolCallId;
  const name = fn.name ?? call.name ?? call.toolName;
  return { ...(id === undefined ? {} : { id }),
    type: callBlock(call) || call.type === undefined ? 'function' : call.type,
    function: { ...(name === undefined ? {} : { name }), ...(args === undefined ? {} : { arguments: typeof args === 'string' ? args : JSON.stringify(args) }) } };
}
export function plainToolText(body: unknown): string | undefined {
  if (!Array.isArray(body) || body.length !== 1) return;
  const block = object(body[0]);
  if (block.type === 'text' && typeof block.text === 'string' && Object.keys(block).length === 2) return block.text;
}
function uploadResult(value: Record<string, unknown>, fallbackId: unknown, legacy: boolean): Message {
  const body = Object.hasOwn(value, 'content') ? value.content : Object.hasOwn(value, 'output') ? value.output : Object.hasOwn(value, 'result') ? value.result : '';
  const status = ['failed', 'error', 'cancelled', 'canceled', 'interrupted', 'aborted'].includes(String(value.status)) ? value.status : undefined;
  const failed = value.isError === true || value.is_error === true || (!legacy && !status && value.success === false);
  const exit_code = !legacy && Number.isInteger(value.exit_code) ? value.exit_code : undefined;
  const content = failed || status || exit_code !== undefined
    ? JSON.stringify({ ...(failed ? { is_error: true } : { status }), exit_code, content: body })
    : typeof body === 'string' ? body : (!legacy ? plainToolText(body) : undefined) ?? JSON.stringify(body);
  const id = value.tool_call_id ?? value.tool_use_id ?? value.toolCallId ?? value.call_id ?? fallbackId;
  return { role: 'tool', content, ...(id === undefined ? {} : { tool_call_id: id }),
    ...(value.name === 'skill' ? { name: 'skill' } : {}) };
}

/** Normalize one source message without deleting task operations or changing its source evidence. */
export function uploadMessages(message: Message, legacy = false): Message[] {
  message = withoutReasoning(message);
  const metadata = uploadMeta(message), messages: Message[] = [];
  if (message.tool_calls !== undefined && !Array.isArray(message.tool_calls))
    return [{ role: message.role, content: text(message.content), tool_calls: message.tool_calls, ...metadata }];
  const calls = message.tool_calls?.map(uploadCall) ?? [];
  const parts = Array.isArray(message.content) ? message.content : undefined;
  if (parts?.some(part => callBlock(part) || resultBlock(part))) {
    const consumed = new Set<number>(), resultCount = parts.filter(resultBlock).length;
    let pending: unknown[] = [];
    const flush = () => {
      const content = text(pending);
      if (content.trim()) messages.push(message.role === 'tool' ? uploadResult({ ...message, content }, undefined, legacy) : { role: message.role, content });
      pending = [];
    };
    // One assistant can carry prose followed by several calls. Only a result or
    // subsequent prose needs a new position in the conversation.
    const appendCalls = (next: Record<string, unknown>[]) => {
      const previous = messages.at(-1);
      if (!legacy && previous?.role === 'assistant') (previous.tool_calls ??= []).push(...next);
      else messages.push({ role: 'assistant', content: '', tool_calls: next });
    };
    for (const part of parts) {
      if (callBlock(part)) {
        flush();
        const call = uploadCall(part);
        const matching = calls.findIndex((candidate, index) => !consumed.has(index) && JSON.stringify(candidate) === JSON.stringify(call));
        if (matching >= 0) consumed.add(matching);
        appendCalls([call]);
      } else if (resultBlock(part)) {
        flush();
        messages.push(uploadResult(object(part), resultCount === 1 ? message.tool_call_id : undefined, legacy));
      } else pending.push(part);
    }
    flush();
    const remaining = calls.filter((_, index) => !consumed.has(index));
    if (remaining.length) appendCalls(remaining);
  } else if (['tool', 'toolResult'].includes(message.role)) {
    messages.push(uploadResult(message, undefined, legacy));
  } else {
    const content = text(message.content);
    if (content.trim() || calls.length) messages.push({ role: message.role, content, ...(calls.length ? { tool_calls: calls } : {}) });
  }
  return messages.map((value, index) => ({ ...value, ...metadata,
    ...(messages.length > 1 && typeof metadata.id === 'string' ? { id: `${metadata.id}:part:${index}` } : {}) }));
}

export function isAnswer(message: Message) {
    if (message.role!=='assistant' || message.tool_calls?.length || message.phase==='commentary' || message.phase==='analysis'
        || ['analysis','agent_event','agent_message','commentary'].includes(String(message.channel))) return false;
    return typeof message.content==='string' ? !!message.content.trim() : !!message.content?.some(item=>
        typeof item==='string' ? !!item.trim() : ['text','output_text'].includes(String(object(item).type)) && !!String(object(item).text ?? '').trim());
}

export function toolCall(id: unknown, name: unknown, args: unknown): Message | undefined {
  if (typeof id !== 'string' || typeof name !== 'string') return undefined;
  return { role: 'assistant', content: '', tool_calls: [{ id, type: 'function', function: { name, arguments: typeof args === 'string' ? args : JSON.stringify(args) } }] };
}
