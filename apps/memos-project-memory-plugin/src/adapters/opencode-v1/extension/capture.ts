import type { Message, TraceInput } from '../../types.ts';
import { Bridge, sendEvent, type Data, type Send } from './bridge.ts';
import type { CreateIdentity } from '../../_shared/create-context.ts';
import { isoTime, messagePart, object } from '../../_shared/transcript.ts';

/** OpenCode-only decoration; other hosts retain the shared Bridge semantics. */
export function captureBridge(agent: string, cwd: string, send: Send = sendEvent) {
  const parents = new Map<string, string>();
  const transport = Object.assign(async (event: Parameters<Send>[0]) => send({ ...event,
    ...(parents.has(event.nativeSessionId) ? { parentNativeSessionId: parents.get(event.nativeSessionId) } : {}) }), {
    stage: send.stage && ((event: Parameters<Send>[0]) => send.stage!({ ...event, parentNativeSessionId: parents.get(event.nativeSessionId) })),
    activation: send.activation && ((agent: string, cwd: string, session?: string) => send.activation!(agent, cwd, session, session ? parents.get(session) : undefined)),
    createContext: send.createContext && ((identity:CreateIdentity) => send.createContext!({ ...identity,
      ...(parents.has(identity.nativeSessionId) ? { parentNativeSessionId: parents.get(identity.nativeSessionId) } : {}) })),
    delivered: send.delivered,
  });
  return { bridge: new Bridge(agent, cwd, transport), parents };
}

function isSummary(info: Data) {
  return info.role === 'assistant' && info.summary === true && (info.mode === 'compaction' || info.agent === 'compaction');
}

export function isContinuation(part: Data) {
  return part.type === 'text' && part.synthetic === true && part.metadata?.compaction_continue === true;
}

export function internalUser(info: Data, parts: Data[]) {
  return info.synthetic || info.isMeta || (parts.length > 0 && parts.every(part =>
    part.type === 'compaction' || part.synthetic || part.ignored));
}

/** One ordered native session per scan. Aliases are capture evidence only, never tool credentials. */
export function openCodeTurnOwner(agent: string) {
  let current: {id: string; text: string[]; progressed: boolean} | undefined;
  let compact: {id: string; auto: boolean; overflow?: boolean; complete: boolean} | undefined;
  const aliases = new Map<string,string>();
  return (info: Data, parts: string | Data[]): string | undefined => {
    const blocks = typeof parts === 'string' ? [{type:'text',text:parts}] : parts;
    if (info.role !== 'user') {
      if (isSummary(info)) {
        if (compact && info.parentID === compact.id) {
          compact.complete = !info.error && !!info.time?.completed && info.finish !== 'error';
        } else compact = undefined;
        return;
      }
      const owner = aliases.get(info.parentID) ?? info.parentID;
      if (current && owner === current.id && !info.error && blocks.some(p => p.type === 'tool' || (p.type === 'text' && p.text?.trim()))) {
        current.progressed = true;
      }
      compact = undefined;
      return owner;
    }
    const pending = compact;
    compact = undefined;
    const internal = internalUser(info,blocks);
    const control = blocks.find(p => p.type === 'compaction');
    if (control && internal) {
      compact = {id:info.id,auto:control.auto === true,overflow:control.overflow,complete:false};
      return;
    }
    if (internal) {
      if (pending?.auto && pending.complete && current) {
        // Kilo marks replay text synthetic even for a preflight overflow (false).
        // Unmarked OpenCode copies are indistinguishable from a genuine repeat.
        const original = current.text;
        const copy = agent === 'kilo-cli' && typeof pending.overflow === 'boolean' && !current.progressed
          && original.length > 0 && blocks.length === original.length
          && blocks.every((p,i) => p.type === 'text' && p.synthetic === true && p.text === original[i]);
        if (blocks.some(isContinuation) || copy) {
          aliases.set(info.id,current.id);
          return;
        }
      }
      current = undefined;
      return;
    }
    const text = blocks.filter(p => p.type === 'text' && !p.ignored && !p.synthetic && typeof p.text === 'string').map(p => p.text);
    current = {id:info.id,text,progressed:false};
    return info.id;
  };
}

/** Project native parts to task evidence before raw or message leaves the adapter. */
export function captureRecords(info: Data, parts: string | Data[], nativeTurnId: string): TraceInput[] {
  if (!info.id || !['user', 'assistant', 'tool'].includes(info.role) || info.synthetic || info.isMeta) return [];
  const records: TraceInput[] = [];
  const time = info.chat_time ?? info.time?.created ?? info.timestamp;
  const add = (sourceId: string, body: Message, sourceTime: unknown) => {
    const chat_time = isoTime(sourceTime);
    const message = chat_time ? { ...body, chat_time } : body;
    records.push({sourceId, nativeTurnId, message, raw: {id: info.id, ...(info.createdAt ? {createdAt: info.createdAt} : {}), message}});
  };
  const call = (id: string, name: string, input: unknown, startedAt?: unknown) => {
    if (id && name) add(`tool-call:${id}`, { role: 'assistant', content: '', tool_calls: [
      { id, type: 'function', function: { name, arguments: typeof input === 'string' ? input : JSON.stringify(input) } },
    ] }, startedAt);
  };
  const result = (id: string, output: unknown, error = false, endedAt?: unknown) => {
    if (id) add(`tool-result:${id}`, { role: 'tool', content: (output === undefined ? '' : output) as Message['content'], tool_call_id: id, ...(error ? { isError: true } : {}) }, endedAt);
  };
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
      if (state.status === 'error' || state.status === 'failed') result(id, state.error ?? state.content, true, end);
    } else if (part.type === 'tool-call') {
      call(part.toolCallId, part.toolName, part.input, part.time?.start ?? part.timestamp ?? time);
    } else if (part.type === 'tool-result') {
      result(part.toolCallId, part.output, part.isError === true, part.time?.end ?? part.timestamp);
    }
  }
  for (const item of info.tool_calls ?? []) call(item.id, item.function?.name, item.function?.arguments, time);
  return records;
}


/** Both OpenCode database formats keep creation and completion as separate clocks. */
export function historyMessageTime(info: Record<string, unknown>): string | undefined {
  return isoTime(object(info.time).created);
}
export function historyCompletionTime(info: Record<string, unknown>): string | undefined {
  return isoTime(object(info.time).completed);
}
