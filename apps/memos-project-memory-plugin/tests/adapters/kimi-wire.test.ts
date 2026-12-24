import assert from 'node:assert/strict';
import test from 'node:test';
import { normalizeTaskTrace } from '../../src/adapters/_shared/task-trace.ts';
import { transcriptRows } from '../../src/adapters/_shared/transcript.ts';
import { historyTime } from '../../src/adapters/kimi-code/history.ts';
import { filterUploadTraces } from '../../src/storage/upload-filter.ts';
import type { TraceInput } from '../../src/adapters/types.ts';

const start = Date.parse('2026-12-24T06:52:45.769Z');
const stamp = (offset: number) => new Date(start + offset).toISOString();
const event = (offset: number, data: object) => ({ type: 'context.append_loop_event', time: start + offset, event: data });
const message = (content: unknown, kind = 'user') => ({ type: 'context.append_message', time: start,
  message: { role: 'user', id: 'prompt-a', content, origin: { kind } } });
const normalize = (raw: object) => normalizeTaskTrace('kimi-code', { sourceId: 'source', raw });

async function replay(rows: object[]) {
  const records: TraceInput[] = [];
  async function* lines() { for (const row of rows) yield JSON.stringify(row); }
  for await (const input of transcriptRows(lines(), 'kimi-code:session-a')) {
    const record = normalizeTaskTrace('kimi-code', input);
    if (record) records.push(record);
  }
  return records;
}

test('Kimi wire captures the user, function, result and final answer at their own native times', async () => {
  const args = '{ "path": "example.txt" }', output = '{"literal":"C:\\\\path"}';
  const rows = [
    { type: 'turn.prompt', input: 'question', turnId: 0, promptId: 'prompt-a', time: start - 1 },
    message([{ type: 'text', text: 'hook context', meta: { source: 'user prompt submit hook' } }, { type: 'text', text: 'question' }]),
    message('date change', 'injection'), message('permission mode', 'injection'),
    event(1, { type: 'step.begin', uuid: 'step' }),
    event(2, { type: 'content.part', part: { type: 'think', think: 'private' } }),
    event(3, { type: 'tool.call', toolCallId: 'call-1', name: 'Read', args: JSON.parse(args), argsRaw: args, uuid: 'call-event' }),
    event(4, { type: 'tool.result', parentUuid: 'call-event', toolCallId: 'call-1', result: { output, durationMs: 1 } }),
    event(5, { type: 'content.part', part: { type: 'text', text: 'answer' }, startedAt: start + 4 }),
    { type: 'turn.ended', reason: 'completed', time: start + 6 },
  ];
  const records = await replay(rows);
  assert.deepEqual(records.map(r => r.message?.role), ['user','assistant','tool','assistant']);
  assert.deepEqual(records.map(r => r.message?.chat_time), [0,3,4,5].map(stamp));
  assert.deepEqual(records.map(r => normalizeTaskTrace('kimi-code', r)), records);
  assert.doesNotMatch(JSON.stringify(records), /hook context|private|permission mode|date change/);
  const project = (traces: TraceInput[]) => filterUploadTraces(traces, 'kimi-code').map(row => row.message!);
  const messages = project(records);
  assert.deepEqual(messages.map(m => m.content), ['question', '', output, 'answer']);
  assert.deepEqual(messages[1]!.tool_calls, [{ id:'call-1', type:'function', function:{name:'Read', arguments:args} }]);
  assert.equal(messages[2]!.tool_call_id, 'call-1');
  assert.equal(messages[0]!.id, 'prompt-a');
  assert.ok(messages.every(m => m.id && m.id !== 'call-1' && m.id !== 'call-event'));
  assert.equal(new Set(messages.map(m => m.id)).size, 4);
  assert.deepEqual(project(await replay(rows)), messages);
  for (const row of rows) assert.equal(historyTime(row), new Date(row.time).toISOString());
});

test('Kimi filters host-generated context by provenance and keeps literal user examples', () => {
  const literal = { type:'text', text:'<hook_result>example</hook_result>' };
  assert.deepEqual(normalize(message([literal]))?.message?.content, [literal]);
  assert.equal(normalize(message('generated', 'notification')), undefined);
  assert.equal(normalize(message([{ type:'text', text:'hook', meta:{source:'user prompt submit hook'} }])), undefined);
  assert.equal(normalize(event(0, {type:'content.part',part:{type:'reasoning',text:'private'}})), undefined);
  assert.equal(normalize({type:'context.append_loop_event',event:{type:'content.part',part:literal},createdAt:stamp(9)})?.message?.chat_time, undefined);
  assert.equal(historyTime({type:'turn.ended',createdAt:stamp(9)}), undefined);
});

test('Kimi preserves raw tool output, failures and older flat events without serializing twice', async () => {
  const literal = '"this is quoted text"';
  const records = await replay([
    { type:'tool.call.started', toolCallId:'one', name:'Bash', arguments:{command:'hello'}, timestamp:stamp(0) },
    { type:'tool.result', toolCallId:'one', result:literal, timestamp:stamp(1) },
    event(2,{ type:'tool.result',toolCallId:'two',result:{output:[{type:'text',text:'exact'}]} }),
    event(3,{ type:'tool.result',toolCallId:'three',result:{output:'failed',isError:true} }),
    { type:'content.part', part:{type:'text',text:'done'}, timestamp:stamp(4) },
  ]);
  const projected = filterUploadTraces(records, 'kimi-code').map(row => row.message!);
  assert.deepEqual(projected.map(m => m.content), ['',literal,'exact',JSON.stringify({is_error:true,content:'failed'}),'done']);
  assert.deepEqual(projected.map(m => m.chat_time), [0,1,2,3,4].map(stamp));
});

test('Kimi snapshot tool calls and native MCP output survive repeated normalization', async () => {
  const output = 'matching result\n<mcp-result-extras>\n{"structuredContent":{"ok":true}}\n</mcp-result-extras>';
  const records = await replay([
    { type: 'context.append_message', time: start, message: { role: 'assistant', content: [{type:'think',think:'internal'}],
      toolCalls: [{id:'native-call',type:'function',name:'mcp__memos__search_project_memory',arguments:'{"query":"exact"}'}] } },
    { type: 'context.append_message', time: start + 1, message: { role:'tool',toolCallId:'native-call',content:[{type:'text',text:output}] } },
  ]);
  assert.deepEqual(records.map(r => normalizeTaskTrace('kimi-code',r)), records);
  assert.doesNotMatch(JSON.stringify(records), /internal/);
  const messages = filterUploadTraces(records, 'kimi-code').map(r=>r.message!);
  assert.deepEqual(messages[0]!.tool_calls, [{id:'native-call',type:'function',function:{name:'mcp__memos__search_project_memory',arguments:'{"query":"exact"}'}}]);
  assert.equal(messages[1]!.content, output);
  assert.equal(messages[1]!.tool_call_id, 'native-call');
});
