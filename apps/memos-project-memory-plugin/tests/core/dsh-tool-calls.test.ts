import { test } from 'node:test';
import assert from 'node:assert/strict';
import { normalizeTaskTrace } from '../../src/adapters/_shared/task-trace.ts';
import { captureEvent } from '../../src/adapters/_shared/transcript.ts';
import { filterUploadTraces } from '../../src/storage/upload-filter.ts';
import { messageRequest } from '../../src/cloud/upload.ts';
import type { Message, TraceInput } from '../../src/adapters/types.ts';

const callId = 'fixture-call';
const time = Date.parse('2026-12-09T03:46:41.627Z');
// Five-source regression layout with synthetic message bodies, identities and command arguments.
function events() {
  return [
    { type: 'user/message', seq: 338, time: time - 1000, data: { id: 'user', role: 'user', source: { kind: 'user' }, content: [{ type: 'text', text: 'KEEP_QUESTION' }] } },
    { type: 'assistant/message', seq: 342, time, data: { message: { id: 'assistant-call', role: 'assistant', content: [
      { type: 'reasoning', text: 'KEEP_REASONING' }, { type: 'text', text: 'KEEP_BODY' },
      { type: 'tool-call', id: callId, name: 'bash', arguments: '{"command":"pwd"}' },
    ] } } },
    { type: 'tool/call', seq: 343, time: time + 4, data: { callId, name: 'bash', arguments: { command: 'pwd' } } },
    { type: 'tool/result', seq: 344, time: time + 97, data: { message: { id: 'result', role: 'tool', toolCallId: callId, content: [{ type: 'text', text: 'KEEP_RESULT' }] } } },
    { type: 'assistant/message', seq: 350, time: time + 4132, data: { message: { id: 'assistant-final', role: 'assistant', content: [
      { type: 'reasoning', text: 'KEEP_FINAL_REASONING' }, { type: 'text', text: 'KEEP_ANSWER' },
    ] } } },
  ];
}
type ScopedTrace = TraceInput & { nativeSessionId: string };
function traces(): ScopedTrace[] {
  return events().map(event => ({ ...normalizeTaskTrace('deepseek-harness', { sourceId: `event:${event.seq}`, raw: captureEvent(event) })!,
    nativeSessionId: 'native', nativeTurnId: 'turn' }));
}
function project(rows: ScopedTrace[], agent = 'deepseek-harness') {
  return filterUploadTraces(rows, agent).map(row => row.message!);
}
const calls = (messages: Message[]) => messages.flatMap(message => message.tool_calls ?? []);

for (const reverse of [false, true]) test(`failed DSH batch layout emits one call with ${reverse ? 'execution event' : 'assistant message'} first`, () => {
  const rows = traces();
  if (reverse) [rows[1], rows[2]] = [rows[2]!, rows[1]!];
  const before = structuredClone(rows), messages = project(rows);
  assert.equal(calls(messages).length, 1);
  assert.equal(messages.filter(message => message.tool_call_id === callId).length, 1);
  for (const body of ['KEEP_QUESTION', 'KEEP_REASONING', 'KEEP_BODY', 'KEEP_RESULT', 'KEEP_FINAL_REASONING', 'KEEP_ANSWER'])
    assert.match(JSON.stringify(messages), new RegExp(body));
  assert.equal(messages.length, reverse ? 5 : 4);
  if (!reverse) assert.equal(messages[1]!.tool_calls?.length,1);
  const wire = messageRequest('user', { id: 'session', agentType: 'deepseek-harness' }, 'space', messages).messages;
  assert.equal(calls(wire).length, 1);
  assert.ok(wire.filter(message => Array.isArray(message.tool_calls) && message.tool_calls.length).every(message => Array.isArray(message.content)));
  for (const body of ['KEEP_QUESTION', 'KEEP_REASONING', 'KEEP_BODY', 'KEEP_RESULT', 'KEEP_FINAL_REASONING', 'KEEP_ANSWER'])
    assert.match(JSON.stringify(wire), new RegExp(body));
  assert.deepEqual(rows, before, 'upload projection must not rewrite captured evidence');
  assert.deepEqual(project(rows), messages, 'projection is deterministic');
});

test('different arguments on the same call ID are preserved as conflicting evidence', () => {
  const rows = traces();
  rows[2]!.message!.tool_calls = [{ id: callId, type: 'function', function: { name: 'bash', arguments: '{"command":"ls"}' } }];
  rows[2]!.raw = { type: 'tool/call', message: rows[2]!.message };
  assert.equal(calls(project(rows)).length, 2);
  assert.equal(calls(project(traces(), 'claude-code')).length, 2, 'other adapters keep their existing projection');
});

test('an assistant preserves prose, parallel calls, original ID and time through the cloud projection', () => {
  const row = traces()[1]!;
  const parts = row.message!.content as any[];
  parts.push({type:'tool-call',id:'second',name:'read',arguments:{file:'a'}});
  const original = structuredClone(row);
  const result = project([row]);
  assert.equal(result.length,1);
  assert.equal(result[0]!.id,row.message!.id);
  assert.equal(result[0]!.chat_time,row.message!.chat_time);
  assert.equal(result[0]!.content,'KEEP_REASONING\nKEEP_BODY');
  assert.deepEqual(result[0]!.tool_calls?.map((call:any)=>call.id),[callId,'second']);
  const wire = messageRequest('user',{id:'session',agentType:'deepseek-harness'},'space',result).messages;
  assert.deepEqual(wire[0]!.content,[{type:'text',text:result[0]!.content}]);
  assert.deepEqual(wire[0]!.tool_calls,result[0]!.tool_calls);
  assert.deepEqual(row,original);
});

test('raw text results lose only redundant wrappers, with metadata and errors preserved',()=>{
  const text=JSON.stringify({messages:['a"b','c\\d']});
  const result=(content:unknown[],extra={})=>{
    const message={role:'tool',tool_call_id:callId,content,...extra};
    return project([{...traces()[3]!,raw:{message},message}])[0]!;
  };
  const block={type:'text',text};
  assert.equal(result([block]).content,text);
  assert.equal(result([block]).tool_call_id,callId);
  assert.equal(result([block,block]).content,JSON.stringify([block,block]));
  assert.equal(result([{...block,annotations:{priority:1}}]).content,JSON.stringify([{...block,annotations:{priority:1}}]));
  assert.deepEqual(JSON.parse(String(result([block],{isError:true}).content)),{is_error:true,content:[block]});
});

test('interleaved calls keep execution order and separate host messages never coalesce',()=>{
  const row=traces()[1]!;
  const parts=row.message!.content as any[];
  parts.push({type:'text',text:'next'},{type:'tool-call',id:'last',name:'finish',arguments:{}});
  const messages=project([row,traces()[4]!]);
  assert.deepEqual(messages.map(m=>[m.content,(m.tool_calls?.[0] as any)?.id]),[
    ['KEEP_REASONING\nKEEP_BODY',callId],['next','last'],['KEEP_FINAL_REASONING\nKEEP_ANSWER',undefined]
  ]);
  assert.equal(new Set(messages.map(m=>m.id)).size,3);
});
