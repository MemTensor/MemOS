import { realpath } from 'node:fs/promises';
import { packageModule } from '../../runtime/paths.ts';
import { commandArgs } from '../_shared/shell-command.ts';
import { object, textField } from '../_shared/transcript.ts';
import type { ShellAdapter } from '../shell-registry.ts';

export const shell: ShellAdapter = {
  input(raw) {
    if (raw.tool_name !== 'mcp__workspace__bash') return;
    return { tool: object(raw.tool_input), sessionId: textField(raw, 'session_id'),
      turnId: textField(raw, 'turn_id'), callId: textField(raw, 'tool_use_id') };
  },
  async parseCommand(command) {
    // Workspace Bash often uses the absolute npm link. Verify its destination
    // before parsing the arguments, and preserve the original command verbatim.
    const absolute = /^[ \t]*(\/[\p{L}\p{M}\p{N}_.\/+@-]+\/memos)(?=[ \t])/u.exec(command);
    if (!absolute) return commandArgs(command);
    const path = await realpath(absolute[1]).catch(() => undefined);
    if (!path || path !== await realpath(packageModule('cli/index'))) return;
    return commandArgs('memos' + command.slice(absolute[0].length));
  },
  accepts(tool) {
    return Object.keys(tool).every(key => ['command', 'description', 'dir_path', 'timeout', 'timeout_ms'].includes(key));
  },
  update(tool, command) {
    return { hookSpecificOutput: { hookEventName: 'PreToolUse', updatedInput: { ...tool, command } } };
  },
};
