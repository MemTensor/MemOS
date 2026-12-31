import { isDeepStrictEqual } from 'node:util';
import type { Message } from '../types.ts';
import { object } from '../_shared/transcript.ts';
import { hasTaskContent } from '../_shared/message-content.ts';

type Trace = { message?: unknown; raw?: unknown; originSessionId?: unknown; nativeSessionId?: unknown; sessionId?: unknown; nativeTurnId?: unknown; conversationId?: unknown };
type Call = { id: string; name: string; args: unknown };
const callBlock = (value: unknown) => ['tool-call', 'tool_use', 'function_call'].includes(String(object(value).type));
function call(value: unknown): Call | undefined {
  const item = object(value), fn = object(item.function);
  const id = item.id, name = fn.name ?? item.name;
  let args = fn.arguments ?? item.arguments ?? item.input;
  if (typeof args === 'string') { try { args = JSON.parse(args); } catch { /* Preserve non-JSON arguments. */ } }
  return typeof id === 'string' && !!id && typeof name === 'string' ? { id, name, args } : undefined;
}

/** DSH logs a call in both assistant/message and tool/call. Keep the first
 * equivalent representation, retaining all surrounding prose and tool results. */
export class DshToolCalls {
  private seen = new Map<string, Call[]>();
  clear() { this.seen.clear(); }

  filter<T extends Trace>(rows: T[]): T[] {
    return rows.flatMap(row => {
      const message = object(row.message) as Message;
      if (message.role !== 'assistant') return [row];
      const session = row.originSessionId ?? row.nativeSessionId ?? row.sessionId;
      const turn = row.nativeTurnId ?? row.conversationId;
      if (typeof session !== 'string' || !session || typeof turn !== 'string' || !turn) return [row];
      const key = (value: Call) => JSON.stringify([session, turn, value.id]);
      const duplicate = (value: unknown) => {
        const candidate = call(value);
        return candidate && this.seen.get(key(candidate))?.some(prior => isDeepStrictEqual(prior, candidate));
      };
      const toolCalls = Array.isArray(message.tool_calls) ? message.tool_calls.filter(value => !duplicate(value)) : message.tool_calls;
      const content = Array.isArray(message.content) ? message.content.filter(value => !callBlock(value) || !duplicate(value)) : message.content;
      const changed = toolCalls?.length !== message.tool_calls?.length
        || Array.isArray(content) && content.length !== (message.content as unknown[]).length;
      const candidates = [...(Array.isArray(message.tool_calls) ? message.tool_calls : []),
        ...(Array.isArray(message.content) ? message.content.filter(callBlock) : [])];
      for (const value of candidates) {
        const candidate = call(value);
        if (!candidate) continue;
        const prior = this.seen.get(key(candidate)) ?? [];
        if (!prior.some(value => isDeepStrictEqual(value, candidate))) prior.push(candidate);
        this.seen.set(key(candidate), prior);
      }
      if (!changed) return [row];
      const clean = { ...message, content };
      if (toolCalls?.length) clean.tool_calls = toolCalls;
      else delete clean.tool_calls;
      if (!hasTaskContent(clean)) return [];
      return [{ ...row, message: clean, raw: { ...object(row.raw), message: clean } }];
    });
  }
}
