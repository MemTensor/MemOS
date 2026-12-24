import { literalMemosArgs } from '../_shared/shell-command.ts';
import { object, textField } from '../_shared/transcript.ts';
import type { ShellAdapter } from '../shell-registry.ts';

export const shell: ShellAdapter = {
  input(raw) {
    if (raw.tool_name !== 'mcp__workspace__bash') return;
    return { tool: object(raw.tool_input), sessionId: textField(raw, 'session_id'),
      turnId: textField(raw, 'turn_id'), callId: textField(raw, 'tool_use_id') };
  },
  parseCommand: literalMemosArgs,
  accepts(tool) {
    return Object.keys(tool).every(key => ['command', 'description', 'dir_path', 'timeout', 'timeout_ms'].includes(key));
  },
  update(tool, command) {
    return { hookSpecificOutput: { hookEventName: 'PreToolUse', updatedInput: { ...tool, command } } };
  },
};
