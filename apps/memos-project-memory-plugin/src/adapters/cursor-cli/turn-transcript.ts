import type { Message, TraceInput } from '../types.ts';
import { asMessage, isoTime, messagePart, sourceRow, object, textField } from '../_shared/transcript.ts';
import { isReasoningPart } from '../_shared/reasoning.ts';
import { normalizeTaskTrace } from '../_shared/task-trace.ts';
import { hasTaskContent } from '../_shared/message-content.ts';

type TurnIdentity = { nativeTurnId: string; nativeSessionId: string; submittedAt: string };
export type TurnIssue = { kind: 'waiting' | 'conflict'; message: string };
export type ParsedTurn = { kind: 'parsed'; readOffset: number; records: TraceInput[]; prose: string[]; user?: Message; terminal: Record<string, unknown> };

export const waiting = (message: string): TurnIssue => ({ kind: 'waiting', message });
export const conflict = (message: string): TurnIssue => ({ kind: 'conflict', message });

export function cursorText(content: unknown): string {
  if (typeof content === 'string') return content;
  return Array.isArray(content) ? content.flatMap(block => ['text', 'input_text', 'output_text'].includes(String(object(block).type)) && typeof object(block).text === 'string' ? [String(object(block).text)] : []).join('') : '';
}

function prompt(message: Message): string {
  const text = cursorText(message.content);
  const match = /^(?:<timestamp>[^]*?<\/timestamp>\s*)?<user_query>\s*\n?([^]*?)\n?\s*<\/user_query>\s*$/.exec(text);
  return (match ? match[1] : text).trim();
}

function appendMessage(records: TraceInput[], receipt: TurnIdentity, raw: Record<string, unknown>, message: Message, at: number) {
  // The generation's persisted source interval proves these are new task
  // records. Its admission timestamp is provenance, not a replay-time guess.
  const record: TraceInput = { sourceId: `cursor:${receipt.nativeSessionId}:${receipt.nativeTurnId}:${at}`, nativeTurnId: receipt.nativeTurnId, raw: { ...raw, createdAt: receipt.submittedAt }, message };
  const append = (body: Message, part: number, sourceId = `${record.sourceId}:${part}`) => records.push({ ...record, sourceId,
    raw: { ...object(record.raw), sourceOrdinal: at, sourcePart: part }, message: messagePart(body, part, message) });
  if (message.role === 'tool' && typeof message.tool_call_id === 'string') {
    append(message, 0, `hook:${receipt.nativeSessionId}:tool-result:${message.tool_call_id}`);
  } else if (message.role === 'tool' && Array.isArray(message.content) && message.content.some(block => object(block).type === 'tool_result' && typeof object(block).tool_use_id === 'string')) {
    for (const [part, block] of message.content.entries()) {
      const id = object(block).type === 'tool_result' ? object(block).tool_use_id : undefined;
      append({ ...message, ...(typeof id === 'string' ? { tool_call_id: id } : {}), content: [block] }, part,
        typeof id === 'string' ? `hook:${receipt.nativeSessionId}:tool-result:${id}` : `${record.sourceId}:${part}`);
    }
  } else if (message.role === 'assistant') {
    const { tool_calls: calls, ...body } = message;
    const content = Array.isArray(message.content) ? message.content : [message.content];
    for (const [part, block] of content.entries()) {
      const id = ['tool_use', 'tool-call', 'function_call'].includes(String(object(block).type)) ? object(block).id : undefined;
      const item: Message = { ...body, content: typeof block === 'string' ? block : [block] };
      if (hasTaskContent(item)) append(item, part, typeof id === 'string' ? `hook:${receipt.nativeSessionId}:tool-call:${id}` : `${record.sourceId}:${part}`);
    }
    for (const [part, call] of (calls ?? []).entries()) append({ role: 'assistant', content: '', tool_calls: [call] }, content.length + part,
      typeof object(call).id === 'string' ? `hook:${receipt.nativeSessionId}:tool-call:${object(call).id}` : `${record.sourceId}:${content.length + part}`);
  } else append(message, 0);
}

export function parseTurn(
  completeLines: Buffer, readOffset: number, receipt: TurnIdentity, expected: Message | undefined, isChild: boolean,
): ParsedTurn | TurnIssue {
  const records: TraceInput[] = [];
  const prose: string[] = [];
  let user: Message | undefined, terminal: Record<string, unknown> | undefined, offset = readOffset;
  for (const line of completeLines.toString('utf8').split('\n')) {
    const at = offset; offset += Buffer.byteLength(line, 'utf8') + 1;
    if (!line.trim()) continue;
    let raw: Record<string, unknown>;
    try { raw = sourceRow(object(JSON.parse(line))); } catch { return conflict('Cursor 原生记录格式无效，等待核对来源'); }
    if (object(object(raw.providerOptions).cursor).isSummary === true) continue;
    const nativeKey = textField(raw, 'generation_id', 'turn_id', 'prompt_id');
    if (nativeKey && nativeKey !== receipt.nativeTurnId) return conflict('Cursor 原生轮次标识与通知不一致');
    if (raw.type === 'turn_ended') { terminal = raw; break; }
    const native = asMessage(raw);
    // Part positions are part of Cursor's source and message IDs. Empty slots
    // are skipped by appendMessage without renumbering the following calls.
    if (native?.role === 'assistant' && Array.isArray(native.content))
      native.content = native.content.map(part => isReasoningPart(part) ? '' : part);
    const normalized = normalizeTaskTrace('cursor-cli', { sourceId: String(at), raw, message: native });
    const message = normalized?.message;
    if (!message) continue;
    if (message.role === 'user' && !(Array.isArray(message.content) && message.content.every(block => object(block).type === 'tool_result'))) {
      if (user || expected && prompt(message) !== prompt(expected) || !expected && !isChild) return conflict('Cursor 原生用户轮次无法唯一关联');
      user = message;
      if (!message.chat_time) {
        // The host clock precedes the native user_query wrapper and carries an explicit UTC offset.
        const clock = /^<timestamp>([A-Z][a-z]+, [A-Z][a-z]+ \d{1,2}, \d{4}, \d{1,2}:\d{2} [AP]M) \(UTC([+-])(\d{1,2})(?::([0-5]\d))?\)<\/timestamp>\s*<user_query>[^]*<\/user_query>\s*$/.exec(cursorText(message.content).trim());
        if (clock && Number(clock[3]) <= 14) {
          const time = isoTime(clock[1] + ' GMT' + clock[2] + clock[3]!.padStart(2, '0') + (clock[4] ?? '00'));
          if (time) message.chat_time = time;
        }
      }
      if (expected) continue; // The submitted input already has its stable Hook identity.
      message.content = prompt(message); // A proven child source owns its delegated input.
    }
    if (!user) return waiting('Cursor 等待本轮原生用户输入');
    // Match Hook text against whole native messages before splitting them for ordering.
    if (message.role === 'assistant') {
      const response = cursorText(message.content);
      if (response) prose.push(response);
    }
    appendMessage(records, receipt, object(normalized.raw), message, at);
  }
  if (!user || !terminal) return waiting('Cursor 等待本轮 turn_ended 完整落盘');
  return { kind: 'parsed', readOffset, terminal, records, prose, user };
}
