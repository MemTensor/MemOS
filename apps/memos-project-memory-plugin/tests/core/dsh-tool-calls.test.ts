import { test } from 'node:test';
import assert from 'node:assert/strict';
import { normalizeTaskTrace } from '../../src/adapters/_shared/task-trace.ts';
import { captureEvent } from '../../src/adapters/_shared/transcript.ts';
import { filterUploadTraces } from '../../src/storage/upload-filter.ts';
import { messageRequest } from '../../src/cloud/upload.ts';
import type { Message, TraceInput } from '../../src/adapters/types.ts';

const callId = 'fixture-call';
const time = Date.parse('2026-12-09T03:46:41.627Z');
// Same five-source layout as failed batch a00013a9-044f-45e1-9b86-791f3ccdb396;
// all message bodies, identities and command arguments are synthetic.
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
  assert.equal(messages.length, 5);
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
