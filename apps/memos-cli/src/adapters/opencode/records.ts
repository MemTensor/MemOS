import type { Message, TraceInput } from '../types.ts';
import type { Data } from '../_shared/native-bridge.ts';
import { isoTime } from '../_shared/transcript.ts';

/** Per-message builders only. Host readers own native shapes, order and turn state. */
export function messageRecords(info: Data, nativeTurnId: string) {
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
  return { records, time, add, call, result };
}
