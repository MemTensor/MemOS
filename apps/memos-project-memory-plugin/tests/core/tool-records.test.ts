import { test } from 'node:test';
import assert from 'node:assert/strict';
import type { Message, TraceInput } from '../../src/adapters/types.ts';
import { filterBindRecords, isBindControl, isTraceControl } from '../../src/adapters/_shared/bind-records.ts';

const call = (id: string, cmd = 'memos space bind --space-id private') => ({ id, type: 'function', function: { name: 'exec_command', arguments: { cmd } } });
const record = (sourceId: string, message: Message, session = 'session', turn = 'turn'): TraceInput & { originSessionId: string } => ({
  sourceId, nativeTurnId: turn, originSessionId: session, raw: { timestamp: '2026-01-01T00:00:00Z', privateBody: 'RAW_PRIVATE', message }, message,
});

test('bind calls and results remain body-free controls while sibling task content survives', () => {
  const rows = [
    record('call', { role: 'assistant', content: 'KEEP_TEXT', tool_calls: [call('bind'), call('other', 'pwd')] }),
    record('result', { role: 'tool', tool_call_id: 'bind', content: 'BIND_BODY' }),
    record('other-result', { role: 'tool', tool_call_id: 'other', content: 'KEEP_RESULT' }),
  ];
  const filtered = filterBindRecords(rows);
  assert.equal(filtered.length, rows.length);
  assert.equal(filtered[0]!.message!.content, 'KEEP_TEXT');
  assert.deepEqual(filtered[0]!.message!.tool_calls, [call('other', 'pwd')]);
  assert.deepEqual((filtered[0]!.raw as { bindCallIds: string[] }).bindCallIds, ['bind']);
  assert.ok(isTraceControl(filtered[1]!));
  assert.ok(isBindControl(filtered[1]!));
  assert.deepEqual(filtered[1]!.message, { role: 'system', content: '' });
  assert.doesNotMatch(JSON.stringify(filtered.slice(0, 2)), /BIND_BODY|RAW_PRIVATE/);
  assert.deepEqual(filtered[2], rows[2]);
  assert.deepEqual(filterBindRecords(filtered), filtered);
});

test('persisted bind controls pair late results only inside the same session and turn', () => {
  const prior = JSON.parse(JSON.stringify(filterBindRecords([record('call', { role: 'assistant', content: '', tool_calls: [call('same')] })])));
  const filtered = filterBindRecords([
    ...prior,
    record('late', { role: 'tool', tool_call_id: 'same', content: 'PRIVATE' }),
    record('other-session', { role: 'tool', tool_call_id: 'same', content: 'OTHER_SESSION' }, 'another'),
    record('other-turn', { role: 'tool', tool_call_id: 'same', content: 'OTHER_TURN' }, 'session', 'another'),
  ]);
  assert.ok(isBindControl(filtered[1]!));
  assert.equal(filtered[2]!.message!.content, 'OTHER_SESSION');
  assert.equal(filtered[3]!.message!.content, 'OTHER_TURN');
});

test('legacy Skill metadata never makes a complete Skill call or result a bind exclusion', () => {
  const rows = [
    record('mixed', { role: 'assistant', content: 'KEEP', tool_calls: [call('bind'), call('skill', 'cat /fixture/skills/memos-project-memory/SKILL.md')] }),
    record('skill-result', { role: 'tool', tool_call_id: 'skill', content: 'SKILL_BODY' }),
  ];
  rows[0]!.raw = { ...rows[0]!.raw as object, skillCallIds: ['skill'] };
  const filtered = filterBindRecords(rows);
  assert.deepEqual((filtered[0]!.raw as { bindCallIds: string[] }).bindCallIds, ['bind']);
  assert.deepEqual(filtered[0]!.message!.tool_calls, [call('skill', 'cat /fixture/skills/memos-project-memory/SKILL.md')]);
  assert.equal(filtered[1]!.message!.content, 'SKILL_BODY');
});

test('conflicting bind and unrelated invocations remain intact', () => {
  const rows = [
    record('one', { role: 'assistant', content: '', tool_calls: [call('same')] }),
    record('two', { role: 'assistant', content: '', tool_calls: [call('same', 'pwd')] }),
  ];
  assert.deepEqual(filterBindRecords(rows), rows);
  const prior = filterBindRecords([rows[0]!]);
  assert.deepEqual(filterBindRecords([...prior, rows[1]!]), [...prior, rows[1]!]);
});

test('bind blocks are removed individually without deleting text or Skill results', () => {
  const rows = [
    record('calls', { role: 'assistant', content: [{ type: 'text', text: 'KEEP' }, { type: 'tool_use', id: 'bind', name: 'Bash', input: { command: 'memos space bind --space-id private' } }, { type: 'tool_use', id: 'skill', name: 'Read', input: { path: '/fixture/skills/memos-project-memory/SKILL.md' } }] }),
    record('results', { role: 'user', content: [{ type: 'tool_result', tool_use_id: 'bind', content: 'BIND_BODY' }, { type: 'tool_result', tool_use_id: 'skill', content: 'SKILL_BODY' }] }),
  ];
  const filtered = filterBindRecords(rows);
  assert.equal((filtered[0]!.message!.content as unknown[]).length, 2);
  assert.equal((filtered[1]!.message!.content as unknown[]).length, 1);
  assert.match(JSON.stringify(filtered), /SKILL_BODY/);
  assert.doesNotMatch(JSON.stringify(filtered), /BIND_BODY|RAW_PRIVATE/);
});
