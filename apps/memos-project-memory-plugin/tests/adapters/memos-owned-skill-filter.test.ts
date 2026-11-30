import { test } from 'node:test';
import assert from 'node:assert/strict';
import type { TraceInput } from '../../src/adapters/types.ts';
import { filterUploadTraces } from '../../src/storage/upload-filter.ts';

const skill = '/fixture/skills/memos-project-memory/SKILL.md';
const cases = [
  ['claude-code', 'Read', { file_path: skill }],
  ['codex-cli', 'read_file', { file_path: skill }],
  ['cursor-cli', 'Read', { path: skill }],
  ['workbuddy', 'Read', { path: skill }],
  ['copilot-cli', 'view', { path: skill }],
  ['deepseek-harness', 'skill', { name: 'memos-project-memory' }],
  ['deepseek-harness', 'bash', { command: `cat ${skill}; cat build.log` }],
  ['prime-agent', 'python_repl', { code: `print(open('${skill}').read()); print('extra')` }],
  ['doubao-work', 'Read', { file_path: skill }],
  ['opencode-v1', 'skill', { name: 'memos-project-memory' }],
  ['opencode-v2', 'skill', { name: 'memos-project-memory' }],
  ['kilo-cli', 'skill', { name: 'memos-project-memory' }],
] as const;
for (const [agent, tool, args] of cases) test(`${agent} uploads ${tool} Skill arguments and complete results`, () => {
  const rows: TraceInput[] = [
    { sourceId: 'call', nativeTurnId: 'turn', raw: {}, message: { role: 'assistant', content: '', tool_calls: [
      { id: 'read', type: 'function', function: { name: tool, arguments: JSON.stringify(args) } },
    ] } },
    { sourceId: 'result', nativeTurnId: 'turn', raw: {}, message: { role: 'tool', tool_call_id: 'read', content: 'SKILL_BODY\nBUSINESS_OUTPUT' } },
  ];
  const original = structuredClone(rows), uploaded = filterUploadTraces(rows, agent);
  assert.deepEqual(rows, original);
  assert.equal(uploaded.length, 2);
  assert.deepEqual(uploaded[0]!.message!.tool_calls, rows[0]!.message!.tool_calls);
  assert.equal(uploaded[1]!.message!.tool_call_id, 'read');
  assert.equal(uploaded[1]!.message!.content, 'SKILL_BODY\nBUSINESS_OUTPUT');
});
