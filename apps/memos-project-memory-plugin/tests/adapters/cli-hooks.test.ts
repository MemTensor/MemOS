import test from 'node:test';
import assert from 'node:assert/strict';
import { hookOutput } from '../../src/adapters/_shared/hooks.ts';

for (const agent of ['cursor-cli','grok-build']) test(`${agent}: the shell hook supplies current identity to unified commands`, () => {
  const result = {sessionId: 'current-session', conversationId: 'current-turn', context: '', overview: '', identifiers: ''};
  const creation = {createContext: 'current-token', createIdentifiers: ''};
  function rewritten(command: string) {
    const response = hookOutput(agent, 'PreToolUse', result, {
      tool_name: agent === 'cursor-cli' ? 'Shell' : 'run_terminal_command', tool_input: {command},
    }, creation) as {updated_input?: {command: string}; hookSpecificOutput?: {updatedInput: {command: string}}};
    return response.updated_input?.command ?? response.hookSpecificOutput?.updatedInput?.command;
  }
  for (const command of ['memos search "decision"', 'memos add "new decision"', 'memos add --space-id A --input materials.json', 'memos space create --name X --domain Y', 'memos space list', 'memos space bind --space-id A', 'memos space unbind --space-id A']) {
    const actual = rewritten(command);
    assert.ok(actual, command);
    assert.ok(actual.endsWith(command));
    if (command.startsWith('memos search')) {
      assert.ok(actual.includes('current-session'));
      assert.ok(actual.includes('current-turn'));
    } else assert.ok(actual.includes('current-token'));
  }
  for (const command of ['pwd', 'echo memos search', 'memos search question; pwd', 'memos space other']) assert.equal(rewritten(command), undefined, command);
});
