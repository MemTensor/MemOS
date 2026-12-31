import { messageRecords } from '../../opencode/records.ts';
import type { TraceInput } from '../../types.ts';
import type { Data } from './bridge.ts';
export { captureBridge } from '../../opencode/bridge.ts';
import { messagePart } from '../../_shared/transcript.ts';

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
export function captureRecords(info: Data, parts: string | Data[], nativeTurnId: string, agent = 'opencode-v1'): TraceInput[] {
  if (!info.id || !['user', 'assistant', 'tool'].includes(info.role) || info.synthetic || info.isMeta) return [];
  const { records, time, add, call, result } = messageRecords(info,nativeTurnId);
  if (info.role === 'tool') {
    result(info.tool_call_id, parts, info.isError === true, time);
    return records;
  }
  const blocks = typeof parts === 'string' ? [{ type: 'text', text: parts }] : parts;
  if (info.role === 'user') {
    const content = blocks.flatMap(part => {
      if (part.synthetic || part.ignored) return [];
      if (part.type === 'text' && typeof part.text === 'string') return [part.text];
      if (agent !== 'kilo-cli' || part.type !== 'subtask' || typeof part.agent !== 'string') return [];
      return [JSON.stringify({subtask:{agent:part.agent,
        ...(typeof part.description === 'string' && {description:part.description}),
        ...(typeof part.variant === 'string' && {variant:part.variant})}})];
    }).join('\n');
    if (content.trim()) add(`message:${info.id}`, { role: 'user', content }, time);
    return records;
  }
  for (const [index, part] of blocks.entries()) {
    if (part.synthetic || part.ignored) continue;
    if (part.type === 'text' && typeof part.text === 'string' && part.text.trim()) {
      add(`message:${info.id}:text:${part.id ?? index}`, messagePart({ role: 'assistant', content: part.text }, `text:${part.id ?? index}`, { role: 'assistant', content: '', id: info.id }), time);
    } else if (part.type === 'tool' && part.state) {
      const state = part.state;
      if (state.status === 'pending') continue;
      const id = part.callID ?? part.id;
      call(id, part.tool ?? part.name, state.input, state.time?.start ?? part.time?.ran);
      const end = state.time?.end ?? part.time?.completed;
      if (state.status === 'completed') {
        const output = state.output ?? state.content;
        const attachments = attachmentTypes(state.attachments);
        result(id, attachments ? {output,attachments} : output, false, end);
      }
      if (state.status === 'error' || state.status === 'failed') {
        // Both hosts carry the running shell preview into the failure's metadata.
        const error = state.error ?? state.content;
        const output = state.metadata?.output;
        const preview = typeof output === 'string' && output.trim() ? output : undefined;
        result(id, preview ? {error,output:preview} : error, true, end);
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

// Do not resolve URLs, forward filenames or include file contents in trace evidence.
function attachmentTypes(input: unknown) {
  if (!Array.isArray(input) || !input.length) return;
  const counts = new Map<string,number>();
  for (const file of input) {
    if (file?.type !== 'file') continue;
    const mime = typeof file.mime === 'string' && /^(?:application\/pdf|image\/(?:jpeg|png|webp|gif)|text\/plain)$/i.test(file.mime)
      ? file.mime.toLowerCase() : 'other';
    counts.set(mime, (counts.get(mime) ?? 0) + 1);
  }
  return counts.size ? Object.fromEntries(counts) : undefined;
}
