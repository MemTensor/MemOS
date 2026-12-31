import type { ShellAdapter } from '../shell-registry.ts';
import { readHostSession } from '../_shared/host-session.ts';
import { object, textField } from '../_shared/transcript.ts';

export const shell: ShellAdapter = {
    // PreToolUse precedes the interactive Bash approval dialog.
    approvalMs: 10 * 60_000,
    input(raw) {
        if (raw.tool_name !== 'Bash') return;
        return { tool: object(raw.tool_input), sessionId: textField(raw, 'session_id'),
            turnId: textField(raw, 'prompt_id'), callId: textField(raw, 'tool_use_id') };
    },
    accepts(tool) {
        return !tool.run_in_background && Object.keys(tool).every(key =>
            ['command', 'description', 'timeout', 'run_in_background'].includes(key));
    },
    boundSession(env) {
        const session = readHostSession(env.MEMOS_PM_BIND_SESSION);
        if (session?.agentType !== 'claude-code' ||
            (env.CLAUDE_CODE_SESSION_ID !== undefined && env.CLAUDE_CODE_SESSION_ID !== session.nativeSessionId)) return;
        return session.nativeSessionId;
    },
    update(tool, command) {
        return { hookSpecificOutput: { hookEventName: 'PreToolUse', updatedInput: { ...tool, command } } };
    },
};
