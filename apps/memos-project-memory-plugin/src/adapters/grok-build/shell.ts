import type { ShellAdapter } from '../shell-registry.ts';
import { object, textField } from '../_shared/transcript.ts';

export const shell: ShellAdapter = {
    input(raw) {
        if (raw.toolName !== 'run_terminal_command') return;
        return { tool: object(raw.toolInput), sessionId: textField(raw, 'sessionId'),
            turnId: textField(raw, 'promptId'), callId: textField(raw, 'toolUseId') };
    },
    update(tool, command) {
        return { hookSpecificOutput: { hookEventName: 'PreToolUse', updatedInput: { ...tool, command } } };
    },
};
