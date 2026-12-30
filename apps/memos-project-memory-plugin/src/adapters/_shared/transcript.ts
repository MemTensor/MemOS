import { stat } from 'node:fs/promises';
import { createReadStream } from 'node:fs';
import { createZstdDecompress } from 'node:zlib';
import { StringDecoder } from 'node:string_decoder';
import { createHash } from 'node:crypto';
import type { Message, TraceInput } from '../types.ts';

/** Preserve short native IDs and derive a stable bounded ID from the entire long value. */
export function boundedMessageId(id: string): string {
  return Buffer.byteLength(id, 'utf8') <= 42 ? id : 'memos:' + createHash('sha256').update(id).digest('hex').slice(0, 36);
}

export function object(value: unknown): Record<string, unknown> {
  return value && typeof value === 'object' && !Array.isArray(value) ? value as Record<string, unknown> : {};
}
export function textField(value: Record<string, unknown>, ...keys: string[]): string | undefined {
  for (const key of keys) if (typeof value[key] === 'string' && value[key]) return value[key] as string;
  return undefined;
}
/** Copy only metadata backed by the source message, never a tool/event identity or inferred member. */
export function messageMetadata(message: Message, raw: unknown): Message {
  const row = object(raw), payload = object(row.payload), data = object(row.data);
  const item = object(payload.item);
  const execution = [item.type, payload.type].some(type => ['CommandExecution', 'McpToolCall', 'FileChange', 'ImageView', 'WebSearch', 'SubAgentActivity'].includes(String(type))
    || /^(?:function|custom_tool|web_search|local_shell|computer|image_generation|file_search|code_interpreter|mcp)_call(?:_output)?$/.test(String(type)));
  const executionIds = new Set([item.id, payload.id, payload.call_id, message.tool_call_id,
    ...(Array.isArray(message.tool_calls) ? message.tool_calls.map(call => object(call).id) : [])].filter(value => typeof value === 'string'));
  const isMessageId = (id: unknown) => !execution || typeof id !== 'string' || !executionIds.has(id);
  // Old stored projections may already contain the execution ID as message.id.
  if (message.id !== undefined && !isMessageId(message.id)) {
    const { id: _executionId, ...body } = message; message = body as Message;
  }
  const sameRole = (value: Record<string, unknown>) => value.role === message.role
    || message.role === 'tool' && value.role === 'toolResult'
    || message.role === 'user' && value.type === 'UserMessage'
    || message.role === 'assistant' && value.type === 'AgentMessage';
  const sources = [object(row.message), object(data.message), ...(row.type === `${message.role}.message` ? [{ ...data, role: message.role }] : []), data, object(payload.message), object(item.message), item, payload, row]
    .filter(value => sameRole(value) && (!value.type || ['message', 'user', 'assistant', 'tool', 'toolResult', 'UserMessage', 'AgentMessage', `${message.role}.message`].includes(String(value.type))));
  const metadata: Record<string, unknown> = {};
  for (const key of ['id', 'chat_time', 'role_id', 'role_name']) {
    if (Object.hasOwn(message, key)) metadata[key] = message[key];
    else {
      const source = sources.find(value => Object.hasOwn(value, key) && (key !== 'id' || isMessageId(value.id)));
      if (source) metadata[key] = source[key];
    }
  }
  if (!Object.hasOwn(metadata, 'id')) {
    const native = sources.find(value => textField(value, 'message_id', 'messageId'));
    const wrapper = ['message', 'user', 'assistant'].includes(String(row.type))
      || !row.type && sameRole(object(row.message)) && !['tool', 'toolResult'].includes(message.role)
        && message.tool_calls === undefined && !(Array.isArray(message.content) && message.content.some(part =>
          ['tool_use', 'tool-call', 'tool_call', 'toolCall', 'function_call'].includes(String(object(part).type))));
    const id = native && textField(native, 'message_id', 'messageId')
      || wrapper && textField(row, 'uuid', 'message_id', 'messageId', 'id');
    if (id && isMessageId(id)) metadata.id = id;
  }
  const times = [metadata.chat_time, ...[message, ...sources].flatMap(value =>
    [value.timestamp, value === row ? undefined : value.createdAt, object(value.time).created, value.time]),
    row.chat_time, object(object(row.info).time).created, row.timestamp, object(row.time).created, row.time, payload.timestamp, payload.createdAt, data.timestamp, data.createdAt];
  const time = times.map(isoTime).find(value => value !== undefined);
  if (time) metadata.chat_time = time;
  else delete metadata.chat_time;
  if (typeof metadata.id === 'string') metadata.id = boundedMessageId(metadata.id);
  const { timestamp, createdAt, time: nativeTime, chat_time, ...body } = message;
  return { ...body, ...metadata } as Message;
}
/** A native message may produce several task records; each keeps its own stable identity. */
export function messagePart(message: Message, part: string | number, parent: Message = message): Message {
  return { ...message, ...(parent.chat_time ? {chat_time: parent.chat_time} : {}),
    ...(typeof parent.id === 'string' ? {id: boundedMessageId(`${parent.id}:part:${part}`)} : {}) };
}
export function isoTime(value: unknown): string | undefined {
  if (typeof value !== 'string' && typeof value !== 'number') return;
  const date = new Date(typeof value === 'number' && value < 1e12 ? value * 1000 : value);
  return Number.isFinite(date.getTime()) ? date.toISOString() : undefined;
}

/** At host ingress, reserve the plugin's createdAt for the actual callback receipt. */
export function sourceRow(raw: Record<string, any>): Record<string, any> {
  if (!Object.hasOwn(raw, 'createdAt')) return raw;
  const { createdAt, ...source } = raw;
  return { ...source, timestamp: source.timestamp ?? createdAt };
}
export function captureEvent(raw: Record<string, any>): Record<string, any> {
  return { ...sourceRow(raw), createdAt: new Date().toISOString() };
}

export function asMessage(raw: unknown): Message | undefined {
  const row = object(raw);
  const candidate = object(row.message);
  if (typeof candidate.role === 'string') return { ...candidate, role: candidate.role, content: candidate.content ?? '' } as Message;
  // Cursor keeps the speaker on the outer record and the body in message.
  if (typeof row.role === 'string' && candidate.content !== undefined)
    return { ...candidate, role: row.role, content: candidate.content } as Message;
  if (typeof row.role === 'string') {
    const { createdAt, ...body } = row;
    return { ...body, role: row.role, content: row.content ?? '' } as Message;
  }
  const payload = object(row.payload);
  // Kimi Code v2 wire records (new product, distinct from legacy kimi-cli).
  if (row.type === 'tool.result') return {role:'tool',content:JSON.stringify(row.result ?? row),tool_call_id:row.toolCallId};
  if (row.type === 'tool.call.started') {
    const args=row.arguments ?? row.args;
    return {role:'assistant',content:'',tool_calls:[{id:row.toolCallId,type:'function',function:{name:row.name,arguments:typeof args==='string'?args:JSON.stringify(args)}}]};
  }
  if (row.type === 'content.part' && row.part) return {role:'assistant',content:[row.part]};
  if (row.type === 'response_item') {
    if (payload.type === 'message' && typeof payload.role === 'string') return { ...payload, role: payload.role, content: payload.content ?? '' } as Message;
    if (payload.type === 'function_call') return { role: 'assistant', content: '', tool_calls: [{id: payload.call_id, type:'function',function:{name:payload.name,arguments:payload.arguments}}] };
    if (payload.type === 'function_call_output') return { role: 'tool', content: typeof payload.output === 'string' ? payload.output : JSON.stringify(payload.output), tool_call_id:payload.call_id };
  }
  if (row.type === 'event_msg' && payload.type === 'user_message') return {role:'user',content:typeof payload.message==='string'?payload.message:JSON.stringify(payload.message)};
  // ACP transcript source (Grok): preserve structured content, do not flatten media.
  const update = object(row.update ?? object(row.params).update);
  if (update.sessionUpdate === 'user_message_chunk' || update.sessionUpdate === 'agent_message_chunk') return {role:update.sessionUpdate==='user_message_chunk'?'user':'assistant',content:[update.content]};
  if (update.sessionUpdate === 'tool_call' || update.sessionUpdate === 'tool_call_update') return {role:'tool',content:typeof update.content==='string'?update.content:JSON.stringify(update),tool_call_id:update.toolCallId};
  return undefined;
}

/** Decode concatenated Zstd frames without materializing the complete transcript. */
export async function* transcriptLines(path: string): AsyncGenerator<string> {
  const size = (await stat(path)).size, text = new StringDecoder('utf8');
  let offset = 0, buffer = '';
  while (offset < size) {
    const file = createReadStream(path, {start: offset, end: size - 1});
    const decoder = path.endsWith('.zstd') ? createZstdDecompress() : undefined;
    const stream = decoder ? file.pipe(decoder) : file;
    file.on('error', error => stream.destroy(error));
    try {
      for await (const bytes of stream) {
        buffer += text.write(Buffer.from(bytes));
        let end: number;
        while ((end = buffer.indexOf('\n')) >= 0) {
          const line = buffer.slice(0, end); buffer = buffer.slice(end + 1);
          yield line;
        }
      }
      const consumed = decoder ? decoder.bytesWritten : size - offset;
      if (!consumed) throw new Error('Compressed transcript made no progress');
      offset += consumed;
    } finally { file.destroy(); stream.destroy(); }
  }
  yield buffer + text.end();
}

/** Preserve the existing IDs and duplicate handling while consuming JSONL progressively. */
export async function* transcriptRows(lines: AsyncIterable<string> | Iterable<string>, sourceNamespace: string): AsyncGenerator<TraceInput> {
  const duplicates = new Map<string, number>();
  const parse = (line: string, last: boolean): TraceInput | undefined => {
    if (!line.trim()) return;
    let raw: unknown;
    try { raw = sourceRow(object(JSON.parse(line))); } catch {
      if (last) return; // A concurrent writer may not have completed the final JSONL record.
      raw = {type:'unparsed', text:line};
    }
    const item=object(raw), msg=object(item.message), payload=object(item.payload);
    const identity=textField(item,'uuid','id','message_id','messageId') ?? textField(msg,'id') ?? textField(payload,'id','call_id');
    const signature=createHash('sha256').update(line).digest('hex');
    const occurrence=(duplicates.get(identity ?? signature) ?? 0)+1;duplicates.set(identity ?? signature,occurrence);
    const sourceId=identity ? `${sourceNamespace}:${identity}:${signature}` : `${sourceNamespace}:record:${signature}:${occurrence}`;
    return {sourceId,raw,message:asMessage(raw),nativeTurnId:textField(item,'turn_id','prompt_id','promptId','generation_id','turnId') ?? (typeof item.turnId==='number'?String(item.turnId):undefined) ?? textField(payload,'turn_id')};
  };
  let pending: string | undefined;
  for await (const line of lines) {
    if (pending !== undefined) { const row=parse(pending,false); if(row) yield row; }
    pending=line;
  }
  if (pending !== undefined) { const row=parse(pending,true); if(row) yield row; }
}

/** Raw rows are retained, including unknown metadata. Snapshot rereads deduplicate by native IDs. */
export async function readTranscript(path: string, sourceNamespace=path): Promise<TraceInput[]> {
  const rows: TraceInput[] = [];
  for await (const row of transcriptRows(transcriptLines(path),sourceNamespace)) rows.push(row);
  return rows;
}
