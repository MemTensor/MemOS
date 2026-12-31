import type { ShellAdapter } from '../shell-registry.ts';
import { object, textField } from '../_shared/transcript.ts';

/** Desktop can filter out the native Mod tool but still supplies per-call Bash hooks. */
export const shell: ShellAdapter = {
    input(raw) {
        if (raw.tool_name !== 'Bash') return;
        const callId = textField(raw, 'tool_use_id', 'call_id');
        if (raw.call_id && raw.call_id !== callId) return;
        return { tool: object(raw.tool_input), sessionId: textField(raw, 'session_id'),
            turnId: textField(raw, 'generation_id'), callId };
    },
    accepts(tool) {
        return !tool.run_in_background && Object.keys(tool).every(key =>
            ['command', 'description', 'timeout', 'run_in_background'].includes(key));
    },
    update(tool, command) {
        return { hookSpecificOutput: { hookEventName: 'PreToolUse', updatedInput: { ...tool, command } } };
    },
};
